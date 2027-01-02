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
| Q2 | "Needed" = the room is outside the zone's band in force now (`current_hold.active_thresholds_for()`, the same edges as the Heat/Cool Threshold sensors). `offset_from_main` and `zone_hvac_action` are attributes | one-way |
| Q7 | The main and bedroom sensors keep their current roles. The bedroom sensor may also be listed as a room, to get an output. No migration | two-way |
| Q13 | R3a under #1353, shipped next | two-way |

## Defaults (recommendations, open to change)

| # | Default | Door |
|---|---|---|
| Q3 | Room band = the zone band in force, exactly; per-room ranges come with Release 5 (#1587). **Since 1.0.42** the zone band moved by the room's target offset, widened while not in use ([steps 2 and 3](#steps-2-and-3-as-built-in-1042)) | two-way |
| Q4 | Away / vacation: keep computing against the setback band; a `band_context` attribute says which. Still so since 1.0.42: away and vacation ignore the room's own target | two-way-ish |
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
- **Advice** (the guide's numbers, until 1.0.55; since 1.0.56 the advice comes from the between-runs gap, see
  [Issue #1930](#rooms-card-24-hour-timeline-between-runs-advice-and-who-steers-issue-1930)): at least 6 h in the season, else `learning`. Heating: mean offset at or below
  -1.5 °F (-0.8 °C) `open_more`, at or above +1.5 °F (+0.8 °C) `close_a_bit`, else `balanced`. Cooling is the same with
  the advice reversed. The limit is compared with the mean in the zone's display unit (scale only), constants
  `ROOM_BALANCE_*` in `const.py`; 0.8 °C is the limit as a Celsius zone reads it, so what the person sees is what the
  rule used. Heating and cooling are shown separately; a season with no observation is empty.
- **Sparkline:** the room's temperature as 3-hour means over the window (56 points, `null` where nothing was read).
- **Off the loop:** the chart log is walked in an executor job (`api.py:ClimateAdvisorRoomsView.get._build`, a
  `short_cpu` entry of the executor registry: about 18 ms for 10 rooms and 1,000 rows, up to about 31 ms with the Steering section's 24-hour lines on a full-scan fallback, Issue #1903); the coordinator reads its inputs on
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
  plausible readings count (`remote_reading_fresh`). Engine: `SetpointSteering._room_steering_context`,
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
  farthest past the limit first, at most two, never "fully close". Since 1.0.56 (#1930) "past the limit" is the room's
  7-day between-runs gap against the between-runs limit.
- **Tests:** `tests/test_room_steering_1353.py`, `tests/test_room_balance_regimes_1353.py`,
  `tests/rooms_panel_1353.mjs` and `tests_ha/test_room_steering_1353.py` (real Home Assistant).

## Release 5 (#1587): rooms with their own targets, priority, in use and blower balancing

Owner approved the plan on 2026-12-15. Delivered in five steps, one PR each, every step usable on its own. Occupant view:
[Rooms](configuration-options.md#rooms) and [Room settings](configuration-options.md#room-settings-issue-1587).

| Step | Scope | State |
|---|---|---|
| 1 | Settings and storage: the five room fields, the five zone settings, the steering occupancy sensor read as the room's in-use entity, the large-offset warning, the pure rules (`room_targets.py`), the fields in the Rooms panel payload. No behaviour change | **built in 1.0.40** |
| 2 | Room targets: each room's target is the zone band plus its offset; the demand sensors judge against it (plus a `target` attribute), the idle band applies, away and vacation ignore rooms, a per-room comfort score | **built in 1.0.42** ([as built](#steps-2-and-3-as-built-in-1042)) |
| 3 | Priority steering: higher-priority in-use rooms win, equal ones are averaged | **built in 1.0.42** ([as built](#steps-2-and-3-as-built-in-1042)) |
| 4 | Blower learning: from blower-only runs that happen anyway plus trial runs; verdicts on the Rooms panel and as attributes | **built in 1.0.41** ([as built](#step-4-blower-learning-as-built-in-1041)) |
| 5 | Blower balancing: runs the blower where the learning says it helps; `binary_sensor.<zone>_blower_would_help_balance`; docs, assistant checks | **built in 1.0.43** ([as built](#step-5-blower-balancing-runs-as-built-in-1043)) |

### Decisions (owner, 2026-12-15)

| Decision | Choice | Door |
|---|---|---|
| Room target | An offset from the zone range replaces the "own range per room" idea. No limits; Settings warns | one-way (stored field) |
| Blower use | Climate Advisor runs the blower itself when its learning says it helps, and publishes a "blower would help balance" entity | one-way (behaviour, entity) |
| Trial runs | Yes, limited, never against the Humid-Air Guard, Outdoor Air Not Suitable, fireplace or fan restriction rules | two-way (limits tunable) |
| When trials run | While the home is away, by default; **Blower Tests While Home** (off by default) also allows them while people are home | one-way (setting key) / two-way (timing) |
| Idle rooms | Wider band, default target ±2 °F, per-zone setting | two-way (default) / one-way (setting key) |
| Balance on/off | Room setting AND optional entity; an unreadable entity counts as on | one-way (fields) |
| Occupancy | One "in use" entity per room, used by balancing, the idle band, priority, steering and the comfort score. Rooms already on "while in use" get their sensor moved into it | one-way (field, migration) |
| Priority | High, Normal or Low per room | one-way (field) |
| Also in this release | Per-room comfort score; away and vacation ignore rooms; demand sensors judge against each room's own target | — |
| Vacation | Counts as away for trials, with the same limits; vacation results tagged and only used for a condition with no home or away result yet | two-way |
| Which zones | Any forced-air zone whose thermostat has fan modes, whatever Fan Control Mode says. HVAC Fan Restriction and the humidity rule still apply | two-way |
| Fan Minimum Runtime | Its runs feed the learning; balancing runs count towards its minutes; its own behaviour is unchanged | two-way |
| Switches | Two per zone, both on by default: **Blower Balancing Learning** (learning, trials and the published signal) and **Blower Balancing Runs** (Climate Advisor runs the blower) | one-way (setting keys) |
| Thresholds | Only the start spread is a setting (default 2 °F). Stop under 1 °F, 30 minutes per run, 6 tests a day while away (3 a day at home, with Blower Tests While Home) and 5 runs per verdict are fixed and tuned in simulation | one-way (setting key) / two-way (values) |

### Storage (step 1, as built in 1.0.40)

Names approved by the owner 2026-12-15 (one-way). No config-entry version bump; an older release ignores every key below
and `rooms.build_room` keeps the room fields when an older release saves a room.

- **Room fields** (optional, on a stored room in `entry.data["rooms"]`; `room_targets.py`):

  | Field | Type | Absent reads as |
  |---|---|---|
  | `target_offset` | float, °F (a difference: the form shows the zone's unit and converts by scale only; an untouched Celsius value keeps the stored °F exactly) | 0 |
  | `in_use_entity` | `binary_sensor` / `input_boolean` / `switch` | always in use |
  | `priority` | `high` / `normal` / `low` (unknown reads as `normal`) | `normal` |
  | `balance` | bool | on (new and older rooms alike; only a stored `false` is off) |
  | `balance_entity` | `binary_sensor` / `input_boolean` / `switch` | not used |

  The Rooms form stores each only when it differs from its default (as `when` is stored only when it limits the room),
  so a room saved with every default is unchanged, and removes it when set back.
- **Zone settings** (`entry.data`, Configure → Rooms → Room settings; `const.py`, read with `room_targets.room_idle_margin_f`
  / `blower_settings`): `room_idle_margin_f` (°F difference, default 2.0, form bounds 0.5 to 10), `blower_balance_learning`
  (default on), `blower_balance_runs` (default on), `blower_balance_start_spread_f` (°F difference, default 2.0, bounds
  0.5 to 10), `blower_trials_when_home` (default off). The temperature ones use the standard °F-delta form fields
  (`config_flow._DELTA_FIELDS_F`, no rounding drift). A save raises the usual "reload needed" notice.
- **One in-use entity, and the migration of "while in use" (read-time, nothing rewritten at setup).**
  `room_targets.room_in_use_entity(room)` is the one reader: the steering field `occupancy_entity` when present, else
  `in_use_entity`. Steering "while in use" (`SetpointSteering._room_is_active`, the steering publisher's listeners)
  reads it. The Rooms form shows it in **In use signal** and writes `in_use_entity`, plus `occupancy_entity` with the same
  entity while the room steers "while in use", so 1.0.17 to 1.0.39 keep steering on it after a downgrade.
  `occupancy_entity` is read first because only this release or later writes `in_use_entity`, and it always writes both
  equal; they differ only when an older release changed the steering sensor after a downgrade, and that newer choice then
  wins. A setup-time migration (the `reconcile_sleep_room` pattern) was not used: it would write every zone's entry once
  for a value the reader already finds, and gain nothing.
- **Unreadable entities.** `room_in_use`: an in-use entity that is missing, `unknown` or `unavailable` counts as in use (a
  wrong "not in use" would let an occupied room drift by the whole idle margin). Steering "while in use" keeps its 1.0.17
  rule (an unreadable entity does not steer) in 1.0.40 and 1.0.41; since 1.0.42 (step 3) it follows `room_in_use` too. `balance_active`: an
  unreadable balance entity counts as on (owner decision).
- **Large offset warning.** From 4 °F, or 2 °C as shown in a Celsius zone (`room_targets.offset_is_large`), the form
  shows `room_offset_large_warning` once for that room and value; submitting again saves it (the `_setpoints_acknowledged`
  pattern). Only a new or changed offset warns. `climate_advisor__check_setup` re-checks saved rooms.
- **Where the blower settings show.** The Room settings form shows them for a zone with a forced-air thermostat (main or
  second, `indoor_temp.forced_air_thermostats`) whose state lists fan modes; hidden fields keep their stored values. The
  Settings tab shows the five zone settings only for a zone with rooms, the blower ones only with a forced-air thermostat
  (`indoor_temp.settings_row_applies`; the tab cannot see fan modes). They sit in the tab's "Rooms and balancing"
  group, followed in the same card by one block per room (Issue #1911): sensor, what it steers and when (with the
  schedule times), target offset, priority, in-use signal, balancing and its entity, each field resolved to the value
  in force (`dashboard_api.room_settings_entry`, sent in `settings_extra.rooms`). `tests/test_settings_tab_rooms_1911.py`
  fails when a stored room field is not shown there.
- **Diagnostics** replace `in_use_entity` and `balance_entity` by `in_use_N` / `balance_N`, like `occupancy_entity`.
- **Rooms panel payload** (`GET /api/climate_advisor/rooms`): each room carries `settings` (`target_offset` in the zone's
  unit, `priority`, `in_use_entity`, `balance`, `balance_entity`), read-only. The panel does not show them yet.

### The rules later steps use (`room_targets.py`, pure, built in step 1)

| Function | Rule |
|---|---|
| `room_target_band(zone_band, offset_f)` | The zone's band in force now, both edges moved by the offset |
| `idle_band(band, margin_f)`, `room_band(zone_band, room, in_use=, idle_margin_f=)` | A room not in use is judged against its target widened by the idle margin on both sides |
| `distance_from_band(temp_f, band)` | Distance outside the band, 0 inside (edges included) |
| `room_in_use(room, state)` | No entity: in use. Unreadable: in use. Else the entity is on |
| `balance_active(room, entity_state)` | The room's setting AND its entity (unreadable counts as on; no entity: the setting alone) |
| `top_priority(items, priority_of)`, `priority_average(values)` | The highest priority present wins; equal ones are averaged |
| `balance_spread_f(samples)` | Priority-weighted mean of each balancing room's distance from its own band (weights high 2, normal 1, low 0.5; two-way, tuned in simulation). None when no room reads |
| `room_idle_margin_f(config)`, `blower_settings(config)` | The zone settings, defaults for anything absent or invalid |

Tests: `tests/test_room_targets_1587.py` (the rules, the form, the settings, metadata), `tests_ha/test_room_targets_1587.py`
(real Home Assistant: the forms, the unit conversion, the warning, the migration and downgrade, the payload).

### Steps 2 and 3, as built in 1.0.42

**Each room's band (`room_tracker.RoomDemandTracker._room_band`).** From the zone's band in force
(`active_thresholds_for()`: schedule, sleep, Prefer Savings, time-of-use bank or expansion, fireplace hold):

| Zone occupancy | Room in use (`room_in_use`) | Band the room is judged against | `target` attribute |
|---|---|---|---|
| home, guest | yes (no entity, on, or unreadable) | `room_target_band(zone, target_offset)` | that band |
| home, guest | no (entity off) | that band widened by `room_idle_margin_f` on both sides (`idle_band`) | the unwidened band |
| away, vacation (`rooms_ignored`) | not read | the zone's band itself (the setback; no offset, no margin) | None |

The demand rule itself (`room_demand.decide_room_demand`: 0.5 °F entry and release, 10-minute hold, dropout grace) is
unchanged; it is fed this band. `delta`, `target_low` and `target_high` are against the band judged; `band_context` stays the
zone's context. The tracker follows each room's in-use entity (`async_track_state_change_event`), so a room is re-judged the
moment its signal changes; occupancy changes arrive through the coordinator update, as before. No usable zone band: the room
shows unavailable, as before.

**Per-room comfort score.** `room_targets.ComfortTally` / `tally_after`, kept per room by the tracker: at each
judgement the time since the previous one is counted when the room's reading was outside the band it is judged against
(since 1.0.56, #1930: the reading itself, not the demand state, whose 0.5 °F release hysteresis kept a room that had just
come back inside counted as outside; piecewise constant, like the zone's Comfort Score), at most `COMFORT_MAX_STEP_MINUTES` (30) per judgement
(a longer gap is a restart or an outage). Local midnight starts a new day (the part after midnight counts). Nothing counts
while the room is unavailable or while away / vacation. **Kept across restarts** (owner decision): the zone's existing
state file holds one additive key, `room_comfort` = `{"version": 1, "day": "YYYY-MM-DD" (local), "minutes": {room id:
float}}`, written with every state save (`coordinator._room_comfort_to_state`, from the live tracker, or before the room
sensors start, from what was read back). At start-up (`_restore_room_comfort`, above the state file's date gate) it is read
back only when `day` is today's local date; another day, another version, a malformed entry, a negative or non-finite value
and a room that no longer exists read as nothing (that room starts at 0). The tracker starts from it with no last
judgement, so the time Home Assistant was down is not counted. Older releases ignore the key. Shown as the demand sensor's `minutes_outside_target` (whole minutes) and
in the Rooms panel payload.

**Demand sensor attributes** (constants `room_tracker.ATTR_TARGET`, `ATTR_MINUTES_OUTSIDE_TARGET`): `target` =
`{low, high}` in the zone's display unit, or None; `minutes_outside_target` = int. **Rooms panel payload:** each room adds
`target` (`{low, high}` or `null`), `in_use` (bool, `null` while ignored or with no reading) and `minutes_outside_target`
(`null` with no reading); the panel shows "Not in use" beside the room's name and greys its strip
(`dashboard.rooms.not_in_use`; Issue #1930 dropped the "outside its target today" line).

**Steering (step 3, `SetpointSteering.room_group_reading`).** `room_steering.group_reading` gained three hooks with
defaults that keep the 1.0.17 rule:

- `value_of`: the room steers with `room_targets.steering_value_f` = its reading less its target offset, so the group is
  compared with the zone's target as before (the group demand entities' `temperature` is that value);
- `counts`: `room_targets.steering_counts`: a room in use always counts; a room not in use counts only once its value is
  more than `room_idle_margin_f` past the loop's comfort target (`_remote_target_f`) on the side the mode defends (heat:
  below, cool: above). With no target yet, or for the group of the other mode, an empty room does not count;
- `pick`: `room_targets.pick_by_priority`: the highest priority among the rooms that count wins; equal ones are averaged.

`used_ids` (the entities' `reading_rooms`) lists the rooms averaged. **"While in use" moved to `room_in_use`**: an in-use
entity that is missing, `unknown` or `unavailable` now counts as in use (1.0.17 to 1.0.41: did not steer), so steering, the
idle band and the comfort score read one rule; the worst a wrong "in use" does is steer within the loop's caps (+4 °F,
never past the opposite edge), while a wrong "not in use" leaves an occupied room unserved. The steering publisher now
follows every steering room's in-use entity. Away and vacation stand steering down through the step-1 gate (`away`), as
before.

Tests: `tests/test_room_targets_steps23_1587.py` (the rules, the tally, the group rule, the engine, the tracker and the
entity, the payload, and a week-long simulation with jsnyder's measured offsets from #1587: short-cycle and long-cycle
offsets of the five rooms, before and after targets, an in-use signal and a wider margin, and which room steers by
priority), `tests_ha/test_room_targets_steps23_1587.py` (real Home Assistant: own target, the empty-room margin and its
helper, the comfort minutes, away, the panel payload, priority, own-target and empty-room steering) and
`tests/rooms_panel_1353.mjs`. The control-engine scenarios in `tools/simulations` do not model rooms (a room's readings are
not part of their format), so the simulation lives in the unit tier, as the R3a no-chatter simulation does.

### Step 4: blower learning (as built in 1.0.41)

Occupant view: with **Blower Balancing Learning** on (the default), a zone with rooms and a forced-air thermostat learns
whether running the furnace blower on its own, with no heating or cooling, evens out the rooms. It learns from every
time the blower runs on its own (the thermostat's after-run fan, Fan Minimum Runtime, the person's own automations) and
from short tests it runs while the home is away. Running the blower to balance the rooms is step 5 (below).

Code: `blower_learning.py` (the pure rules, strict typed), `blower_balance_live.py` (one per zone, owned by the
coordinator: listeners, the 5-minute tick, the tests), `fan_owner.command_blower_trial` (the fan-only command).

- **The spread it measures.** Each balancing room's distance from the main sensor's reading plus the room's offset
  (`balance_spread_f` with a zero-width band at that target), priority-weighted. While home only rooms in use count;
  while away or on vacation every balancing room counts. Using the main sensor rather than the comfort band keeps the
  spread meaningful during an away setback, when every room is inside the wide band.
- **Situations.** Season (heating / cooling: the thermostat's mode, else the last heating or cooling run), any door or
  window open, and time since heating or cooling last ran (during the after-run fan, under 30 minutes, 30 minutes to
  2 hours, longer): 16 situations, keyed `"<heating|cooling>|<closed|open>|<after_run|under_30|30_120|longer>"`.
- **A run.** It opens when the blower runs with no heating or cooling right after a moment when it did not (never on the
  first sample after a restart). Heating, cooling, a fire or a window change cut it (not counted). It closes when the
  blower stops, or is measured at its first sample 30 minutes in (then no new run opens until the blower stops). Runs
  under 5 minutes, or starting with the rooms already within 0.5 °F, are not counted.
- **Normal drift is subtracted.** The run's fall in spread minus the fall over a matched quiet stretch (no blower, no
  heating or cooling, no fire, the same windows) of the same length: the stretch just before the run (a sample 0.5 to 2
  run lengths back, closest to one length, scaled), else the stretch just after a run that stopped (the after-run fan
  has no quiet stretch before it). No matched stretch: not counted. The observer is in memory only.
- **Verdicts** (per situation, from the last 20 home-or-away results and, separately, the last 20 vacation results):
  helps when at least 5 runs average 0.5 °F or more of improvement, doesn't help when at least 5 runs average less, not
  known yet otherwise. Vacation results are used only for a situation with no home or away result. All two-way, tuned in
  simulation.
- **Tests** (`trial_refusal`, checked in this order): learning on; a forced-air thermostat with fan modes that turn the
  blower on and back off (with two thermostats, the forced-air one only); not observe-only; away or vacation, or home with
  **Blower Tests While Home** on and not in the sleep window; at least 10 minutes since the home emptied; no fire; nothing
  keeping the blower off (start-up, Climate Advisor's own fan session, the occupant's fan override or fan-off hold, the
  Humid-Air Guard, Outdoor Air Not Suitable, HVAC Fan Restriction); heating and cooling idle on every thermostat of the
  zone, and idle for at least 2 minutes (so the after-run fan has stopped); the blower not already running; at most 6
  tests a day (3 at home) and one an hour; the situation's verdict not known yet (a vacation-only verdict is tested again
  while away); the spread at least 1 °F away, 2 °F at home. A test runs the blower 15 minutes and is measured like any
  other run (source `trial`).
- **A test ends early** when heating or cooling starts, a fire is lit, someone comes home (without the home setting),
  observe-only turns on, the forced-air thermostat changes, learning is turned off, or the Humid-Air Guard, Outdoor Air
  Not Suitable, HVAC Fan Restriction or a fan override starts blocking. Climate Advisor sends the blower back to its idle
  value, unless the person (or their automation) changed it during the test: then it is theirs and is left alone
  (released).
- **Whose blower, and when the off is done** (`blower_handoff.py`, shared by tests, balancing runs and the fireplace's
  circulation). A cloud thermostat shows a fan change minutes late, so a reading other than on is the person's only after
  the fan has read on, and 4 minutes or more after the start. The blower-off is always sent, and is owed (`off_pending`,
  survives a restart) until it has settled: a reading that is not on, 4 minutes after the off (10 when the run was never
  seen on). While the fan still reads on, the off is sent again about every 5 minutes, 3 times; then Climate Advisor
  gives up, with a WARNING and an Activity row (`blower_balance_ended`, `why` `off_unconfirmed`). A fan that went off
  after a resend and is on again is the person's. No test or run starts while an off is owed. Known trade-off: a fan the
  person turns on within a few minutes of a run's end may be turned off once.
- **Fan Minimum Runtime.** While a test runs, its cycle waits (retry in 5 minutes); test minutes of the last hour count:
  enough of them skip the hour's run (checked again in an hour), fewer shorten it (never under 5 minutes). Its own
  behaviour is otherwise unchanged. The test's blower is Climate Advisor's own: the untracked-fan backstop, the
  hvac-off fan assert and the start-up fan reconcile leave it alone, and the Fan Status sensor reads `active`.
- **Persisted** under one key of the zone's state file, `blower_balance` (version 1): `results` (situation → list of
  `{at, imp, src, occ}`), `trial_day`, `trials_today`, `home_trials_today`, `last_trial_at`, `last_hvac_mode`,
  `last_hvac_end`, `off_pending`. An older release ignores the key; junk entries are dropped on load.
- **The situation shown** (Issue #2177): `context` and `verdict_now` are null while heating or cooling runs, and
  `hvac_running` says which (`heating` / `cooling`, else null); the page then says it is running, so the blower isn't
  needed on its own. After-run fan is shown only while the blower really runs on after the heat stops; with the blower
  off the first two minutes read as under 30 minutes.
- **Shown.** Rooms panel payload `blower_balance` (`learning`, `hvac_running`, `context`, `verdict_now`, `verdicts` per situation with
  `verdict` / `runs` / `mean_f` / `vacation_only`, `trial`, `trials_today`, `runs_needed`, `home_tests`, `home_tests_hint` (tests a day that Blower Tests While Home would add, while this season is unfinished; else null); null without rooms or a
  forced-air thermostat) and a section under the rooms table; Status payload `blower_test` (`{until}` while a test runs)
  and a Status card line; the `blower_balance` attribute of `sensor.<zone>_fan_status` (`learning`, `context`,
  `verdict_now`, `verdicts` as situation → `helps` / `no_help` / `unknown`, `testing`); Activity rows
  `blower_trial_started` / `blower_trial_ended`; INFO logs `Blower run measured`, `Blower run not counted`, `Blower test
  started`, `Blower test ended`, `Blower test released`.

Tests: `tests/test_blower_learning_1587.py` (the rules), `tests/test_blower_balance_live_1587.py` (the live learning with
a stand-in coordinator), `tests/test_blower_trial_engine_1587.py` (the command, ownership, Fan Minimum Runtime),
`tests/test_blower_left_on.py` (late readings, lost blower-offs, restarts, the fireplace),
`tests/rooms_panel_1353.mjs` (the panel section), `tests_ha/test_blower_learning_1587.py` (real Home Assistant: a test
after everyone leaves, measured and shown; released to the person; observe-only, outdoor air, learning off; home tests;
the owed blower-off after a restart).

### Step 5: blower balancing runs (as built in 1.0.43)

Occupant view: while people are home, when the rooms drift at least **Blower Balancing Start** (default 2 °F) apart and
the learning says the blower helps in the current situation, Climate Advisor runs the furnace blower on its own (no
heating or cooling) until the rooms are within 1 °F, for at most 30 minutes, then waits at least 30 minutes before
another run. With **Blower Balancing Runs** off it never runs the blower for this, but the new entity still says when it
would.

Code: `blower_learning.py` (`balance_refusal`, `would_help`, `balance_stop_f`, the constants), `blower_balance_live.py`
(one blower-run slot shared by tests and balancing runs, kind `trial` or `balance`), `binary_sensor.py`
(`ClimateAdvisorBlowerWouldHelpBinarySensor`), the existing `fan_owner.command_blower_trial` for the command.

- **The spread** is the same one the learning uses: the priority-weighted average distance of the in-use balancing rooms
  from their targets (`room_targets`).
- **A run starts** (checked at each step, before tests) when: Blower Balancing Learning and Blower Balancing Runs are on;
  the forced-air thermostat (with two thermostats, the forced-air one only) has fan modes that can turn the blower on and
  back off; not observe-only; someone is home (not away or vacation); no fire; nothing keeping the blower off (Humid-Air
  Guard, Outdoor Air Not Suitable, HVAC Fan Restriction, start-up, Climate Advisor's own fan session, the occupant's fan
  override or fan-off hold); heating and cooling idle for at least 2 minutes, so the after-run fan has finished; the
  blower not already running; at least 30 minutes since the last balancing run ended; a known season; the verdict for
  the current situation is "helps"; the spread at least the start spread. The sleep window does not block runs (a run is
  the blower alone, the quietest thing the system does, and a sleeper may be in a room that drifted).
- **A run stops** when the spread falls under the stop spread (1 °F, or half the start spread if that is smaller), after
  30 minutes, or early on the same events that stop a test (heating or cooling starts, a fire is lit, a fan rule starts
  blocking, a fan override) and also when everyone leaves, Blower Balancing Runs is turned off, or the zone is unloaded.
  The blower goes back to its idle value by the same rules as after a test (step 4, "Whose blower, and when the off is
  done"): one the person changed is theirs (released, never adopted or stopped).
- **Learning.** A balancing run is a blower-only run like any other, so it is measured and stored with `src` `balance`.
  Its minutes count toward Fan Minimum Runtime. The 30-minute gap is kept in memory only, so a restart may allow a run
  straight away.
- **The entity** `binary_sensor.<zone>_blower_would_help_balance` (unique id `<entry_id>_blower_would_help_balance`) is
  created for a zone with rooms and a forced-air thermostat (removed from the registry otherwise). It is unavailable
  while Blower Balancing Learning is off or the fan modes cannot turn the blower on and off. It is on when the verdict
  for the current situation is "helps", the spread is at least the start spread, someone is home, and no fire or fan rule
  blocks the blower; once on it stays on until the spread falls under the stop spread. It is off while heating or
  cooling runs, because the blower is on with it (Issue #2177). It ignores Blower Balancing Runs, observe-only and the
  occupant's own fan holds, so it can drive the person's own
  automations. Attributes: `context`, `verdict`, `spread`, `start_spread`, `blocked_by` (`fireplace`,
  `humid_air_guard`, `outdoor_air`, `fan_restriction`), `balancing`.
- **Shown.** Status payload `blower_balancing` (`{since, until}` while a run is on) and a Status card line; Rooms panel
  payload `blower_balance` adds `runs`, `balancing` and `would_help`, shown under the rooms table; the Fan Status sensor's
  `blower_balance` attribute adds `balancing`; Activity events `blower_balance_started` (`context`, `spread_f`) and
  `blower_balance_ended` (`why`); INFO logs `Blower balancing run started`, `Blower balancing run ended`, `Blower
  balancing run released`, `Blower would help balance: on/off`. The assistant's `describe_zone` adds `blower_balancing`
  and `check_setup` reports a forced-air thermostat whose fan modes cannot turn the blower on and off.

Tests: `tests/test_blower_balancing_runs_1587.py` (the rules, the live runs with a stand-in coordinator, the entity, the
assistant summary), `tests_ha/test_blower_balancing_1587.py` (real Home Assistant: a run at home until the rooms even
out, runs off with the signal kept, nobody home, observe-only, released to the person, the owed blower-off after a
restart, the entity's availability, the assistant).

## Rooms card: Steering section (Issue #1903)

Occupant view: the dashboard's Rooms card (Analysis tab) gets a "Steering the thermostat" section for a zone with at
least one steering room (the bedroom room does not count). Before, steering showed only in entity attributes.
Display only: nothing here changes how the rooms steer, and the card has no write path.

- **What it shows.** Whether steering is on now; if not, why, in plain words (Climate Advisor's automation off, observe
  only, the thermostat not set to heat or cool, each stand-down of the loop: you changed the thermostat, a manual
  override, away or vacation, a door/window pause, the fan, an open window or door, one that just opened, the
  fireplace; the room sensors not reporting, the last offset being cleared, the bedroom sensor's night, no room set
  to steer now, no room counting now, or waiting for Climate Advisor's next heating or cooling setting). While on, a
  note for a held offset (a door just opened), the start of a context and an offset at its limit. Then the group
  steering (standing down: the group of the loop's mode; with no mode yet, every group that has rooms) with its
  combined reading against its target; the thermostat setting against the Normal comfort target and the push
  between them; a table of the steering rooms (what each steers, its priority, in-use state and target offset, and
  whether it counts now: counts, not counted now, not steering at this time, or in the other group); and two small
  24-hour lines side by side, the push and the thermostat setting, each with its range.
- **Data.** `GET /rooms` field `steering` ([rest-api.md](rest-api.md); name and shape need owner approval as a one-way
  API field), built in one place, `room_steering_live.steering_card`. The live part is the zone's
  `RoomSteeringPublisher` snapshot, re-read on the loop when the card asks (`steering_card_inputs`), so the card and
  the five entities agree. The snapshot gains three display-only facts: the loop's `context` (from
  `RoomSteeringView.context`, `remote_offset_state().context`), the steered thermostat's mode and observe only; the
  entities' states and attributes are unchanged. `steering_reason` turns the snapshot into one `reason` code
  (`STEERING_REASONS`, each a `dashboard.rooms.steer.reason.*` message).
- **The 24-hour lines** read the chart log rows the card already walks. The setting line is each row's `setpoint`
  (what Climate Advisor last told the thermostat). The push line is each row's `steer_f` (since 1.0.46, below): the
  rooms' own offset then, so the bedroom sensor at night, a remote main sensor and the humid-air lowering are not on
  it (they still move the setting line); the card says so under the lines. Rows hold about every 30 minutes plus every
  heating/cooling change and setpoint echo; each line is held flat between rows.
- **`steer_f` on the chart log (1.0.46, owner approved: one optional field on the existing rows).** Every chart log
  row of a zone with at least one steering room carries `steer_f`: the rooms' steering offset on the thermostat when
  the row was written, a signed difference in internal °F (heat +, cool -), 0 while the rooms hold none. It is
  `SetpointSteering.room_steering_offset_in_force_f`: the loop's offset while the rooms' context is the one in force
  (also while it is held for a window or door, or eased off after the rooms' context ended), 0 in observe only and
  in any other context (`sleep`, `main`). A zone with no steering room writes no key, so its rows are unchanged. All
  five row writers of the chart part pass it (`chart.steer_f`, which never raises into a row). Same retention
  as the rest of the row. `get_chart_data()` strips it from `state_log` (`chart_data.CHART_LOG_STATE_LOG_STRIPPED_KEYS`); the
  hourly and daily summaries do not carry it. **Older rows:** a row without `steer_f` is unknown, never 0: its point
  has `push: null` and the push line has a gap there (the setting line is unaffected), with a note on the card while
  any point in the window is unknown; with no recorded push at all the push figure says it has not been recorded yet.
  After an upgrade the gap fills within 24 hours. **Downgrade:** an older version ignores the field (its card goes
  back to the setting less the comfort target).
- **Units.** Temperatures in the zone's display unit; the offset and the push are differences (scale only).
- **Layout.** The section sits under the room table and above the blower section. On a phone the two lines stack and
  the steering table scrolls sideways like the room table.
- **Tests:** `tests/test_rooms_steering_card_1903.py` (each reason, the history window and units, the shape, the
  endpoint, the reason codes against the card's catalog keys), `tests/test_steering_push_log_1903.py` (`steer_f`:
  only the rooms' context counts, every row writer passes it, written only when given, stripped from `state_log`,
  old rows unknown), `tests/rooms_panel_1353.mjs` (the section on and off, each reason, both groups, Celsius, no
  history, gaps for old rows, translations, escaping), `tests_ha/test_steering_push_log_1903.py` (real Home
  Assistant: the bedroom sensor's night raise is on the setting line but not the push line, the rooms' steps are, an
  old row is a gap, advice-only rooms write no `steer_f`) and
  `tests_ha/test_rooms_steering_card_1903.py` (real Home Assistant: steering at the cap matches the thermostat and the
  entities, the line shows the 2 °F step and the cap, away and observe only named, rooms with no reading, advice-only
  rooms with no section).

## The fireplace room (Issue #1920, as built in 1.0.54)

Occupant view: a fire warms its own room far more than the rest of the house; while that room kept steering, its high
reading held the thermostat back and the other rooms cooled. Now the fireplace room is left out while the fire burns.

- **Which room** (one-way, owner approved): an optional stored room field `fireplace` (bool, stored only as `True`;
  absent reads as False, so every older room is "no"). The Rooms form shows it as **Has the fireplace**; only one room
  may have it (`room_fireplace_duplicate`). With none marked, the room whose sensor equals the zone's
  `fireplace_room_sensor` is the fireplace room (`rooms.fire_room`). An older release ignores the field.
- **When it is left out** (`FireplaceLive.excluded_room_id`): while the fireplace session is on and
  for its after-heat tail, the same rule as the learning mask (`FireplaceSession.masks_learning`): until the room is
  within `TAIL_CONVERGED_F` (1 °F) of the main sensor, at most `TAIL_MAX_S` (6 h), or `TAIL_FIXED_S` (4 h) when the
  room reads nothing. The tail is judged on the fireplace room's own sensor (with no fireplace room, on the Fireplace
  Room Sensor, as before). The fireplace part mirrors the id into the engine on every fireplace step
  (`SetpointSteering.set_fire_room_excluded`).
- **Steering** (`room_steering.group_reading(excluded=...)`): the room is left out of both groups (no reading,
  priority or average) and listed in the group's `excluded_ids`. With no other room counting, the rooms' context ends
  and the thermostat follows its normal target, as with no reading; the Rooms card and the API say
  `fireplace_room`, and the room's row reads "Left out while the fire burns". With Fire Holds Heating at Away on, the
  loop's `fireplace` stand-down still applies first.
- **Balancing**: the blower learning's spread is worked out without the room (`BlowerBalanceLive.spread_f`), and a
  run whose room set changes mid-run, or whose quiet stretch has another set, is not measured (`Sample.left_out`).
  The register advice (`room_balance.build_room_balance(fire_room_id=)`) does not count the room's samples on chart
  rows whose `learn_excl` holds `fireplace`. The fireplace's own blower circulation is unchanged.
- **Tests:** `tests/test_fire_room_steering_1920.py`.

## Rooms card: 24-hour timeline, between-runs advice and who steers (Issue #1930)

As built in 1.0.56. Everything below is added to the rooms payload ([rest-api.md](rest-api.md)); nothing stored except
one additive chart-log field.

- **Chart-log `steer_by` (owner approved).** Each row written while something steers the thermostat for a room records
  `{"ids": [room ids], "push_f": signed push in °F}`: the rooms of the group in use (`rooms` context), or the bedroom
  room's id (`rooms.bedroom_room_id`, `"bedroom_sensor"` when no room has the sleep sensor) while the sleep window's
  bedroom sensor steers. Absent when nobody steered, while a remote main sensor steers, in observe-only mode and while
  the steered thermostat is not set to heat or cool. Source: `SetpointSteering.steering_who_now` /
  `steer_by_now`; the coordinator re-checks the value (`chart.steer_by`) and passes it to every
  `ChartLog.append`. It is left out of the state log's copy of the chart log. Older rows lack it; older releases ignore it.
- **The day.** `day` = `{start, end}`: the last 24 hours (`ROOM_BALANCE_DAY_HOURS`). `heating_runs` lists the
  stretches of heating or cooling rows within it (`{from, to, season}`), merged while touching.
- **Strip.** Per room, `strip` = `[{from, to, where}]` over the day: the reading on each row against the room's own
  target, the row's `lower`/`upper` band moved by the room's current target offset (`below` / `in` / `above`).
  `unknown` before the first row, on rows without a band or reading, on Away / Vacation rows (the row's `occupancy`)
  and across a gap longer than `ROOM_BALANCE_MAX_GAP_MINUTES`. Touching equal pieces are merged. `avg_24h` is the
  time-weighted mean reading over the known part of the day (`null` with none).
- **Between runs.** `between_runs` = `{h24, d7}`, each `{gap, hours, learning}`: the time-weighted mean signed distance
  from the nearest edge of the room's own target (0 inside, negative below, positive above), only on rows where the
  system was idle (`hvac` empty, `idle`, `off` or `fan`), not Away / Vacation, and not the fireplace room on rows whose
  `learn_excl` holds `fireplace`. `learning` under `ROOM_BALANCE_BETWEEN_MIN_HOURS_24H` (6 h) for 24 hours and
  `ROOM_BALANCE_MIN_HOURS` (6 h) for 7 days; `gap` is `null` with no observation.
- **Advice.** Each season block's `advice` comes from `between_runs.d7`: learning → `learning`; gap at or below
  -limit → heating `open_more` (cooling `close_a_bit`); at or above +limit → heating `close_a_bit` (cooling
  `open_more`); else `balanced`. The limit is `ROOM_BALANCE_BETWEEN_LIMIT_F` 0.5 °F / `_C` 0.3 °C, compared in the
  display unit; it is in the payload as `between_limit`, the hour minimums as `between_min_hours`. A season block still
  appears only once the room was observed in that season, and its `offset` (while the system runs) is unchanged.
- **Caution.** `caution` on a season block: `overheat` / `overcool` when the advice asks for a change and the room's
  offset while the system runs (6 h or more) is already at least the old limit (1.5 °F / 0.8 °C) the other way:
  heating `open_more` with offset ≥ +limit → `overheat`, `close_a_bit` with offset ≤ -limit → `overcool`; cooling
  mirrored. Else `null`. Suggestions carry the season block's `caution` and the `gap`.
- **Steered.** `steered` = `{h24_hours, d7_hours, segments: [{from, to, push}]}` from the rows' `steer_by` naming the
  room; segments only within the day. `steer_known_since` (zone) is the first row in the 7 days that carries `steer_by`,
  or `null` (before 1.0.56 nothing was recorded, so a room with no hours may simply predate it).
- **Steering now.** `steering_now` = `{who, room_ids, setting, target, push, reading, until, reason}`, built on the
  server from the same sources as the status payload (the steering snapshot and the remote-offset loop state), so a
  card needs no other call: `away` while Away / Vacation (reason `away`); `rooms` while the rooms steer (setting =
  comfort target plus the push, target = the group's band edge, reading = the group's value); `bedroom` in the sleep
  window (`until` = wake time); `remote` for a remote main sensor; else `main`, with the steering snapshot's reason.
- **Comfort minutes.** `minutes_outside_target` now counts only the time the reading was outside the band judged.
- **Service.** `climate_advisor.get_rooms` (`entry_id`, response only) returns the same body as the endpoint; both use
  `api.async_rooms_payload`, which walks the chart log in an executor job.
- **Tests:** `tests/test_rooms_timeline_1930.py`.
## Rooms card for any dashboard (Issue #1930, as built in 1.0.58)

- **What it is:** `frontend/ca_rooms_card.js`, the custom element `climate-advisor-rooms-card` (dashboard type `custom:climate-advisor-rooms-card`, owner-approved name), with an editor (`climate-advisor-rooms-card-editor`) and a card picker entry ("Climate Advisor rooms"). Config: `entry_id` (the zone). Plain JS in a shadow root, no build step, no outside addresses.
- **Loaded automatically:** the first zone to set up calls `frontend.add_extra_js_url` with `/climate_advisor/frontend/ca_rooms_card.js?v=<version>` once per Home Assistant run (`_register_rooms_card`, flag `climate_advisor_rooms_card_registered` in `hass.data`, never cleared: the static path also lives for the whole run). Without Home Assistant's frontend it only logs a warning.
- **Its files:** once per page, from its own folder with the same `?v=`: `intl-messageformat.iife.js`, `i18n.js`, then the catalogs (`i18n/index.json`, `i18n/dashboard/en.json` and `i18n/dashboard/<language>.json` for `hass.locale.language`, resolved like the dashboard; English alone for English or an unknown language), then `ca_warn.js` and `ca_rooms_view.js`. The card sets `window.CAI18N_EMBEDDED` first, so `i18n.js` leaves Home Assistant's own `<html lang/dir>` alone.
- **Data:** `climate_advisor.get_rooms` through the websocket (`call_service`, `return_response: true`): when shown, every 5 minutes, and when one of the zone's room sensors (comfort demand / comfort delta, found through `hass.entities` and `hass.devices`) changes, never more than once a minute (one catch-up fetch at the end of the minute). It draws with `CARoomsView.render(container, payload, {unit, styleRoot})` and later calls `update`.
- **Theme:** Home Assistant's colours (`--primary-text-color`, `--secondary-text-color`, `--card-background-color` / `--ha-card-background`, `--divider-color`, `--primary-background-color`, `--secondary-background-color`) are mapped onto the dashboard's colour names; the meaning colours keep the dashboard's light and dark palettes, chosen by `hass.themes.darkMode`.
- **Errors, in the card:** no zone chosen, Climate Advisor not loaded (no `get_rooms` service), zone not found (`unknown_zone`), any other failure with its reason, and the card's files not loading. Words: `dashboard.rooms_card.*`.
- **Tests:** `tests/test_rooms_card_1930.py` (registration once with the version, through the real `async_setup_entry`; no outside addresses; catalogs) and `tests/rooms_card_1930.mjs` (the element with a fake `hass`, in CI's node step).

## Not in R3a

- Room readings in control, learning, the sleep offset loop or recalibration.
- Per-room targets, priority and scores (R5, #1587: settings stored since 1.0.40, targets, priority and scores since
  1.0.42, blower learning since 1.0.41, above). (Steering, the bedroom migration and the balancing split shipped in 1.0.17, above.)

## Roadmap after R3a

- **R3b, balancing advice** (its display half is PR 5 above): each room's offset from the main sensor, sampled every 5 min only while `hvac_action`
  is heating or cooling, kept per season; ranked suggestions (never "fully close", at most two at a time).
- **R3c, steering and the bedroom migration:** per-entry "drives" (heat/cool/both) and "when" (always, schedule,
  sleep window, occupancy); generalises the #1194 outer loop; the bedroom sensor becomes one entry; zone-level
  "steering active" / "dampers fully open" entities and the blueprint.
- **R5, rooms with their own targets (#1587):** a target offset and a priority per room, one in-use entity per room
  (idle rooms judged with a ±2 °F margin), balancing on/off per room, per-room comfort scores, away/vacation ignore rooms,
  and blower balancing. Plan, decisions and step 1 as built: [Release 5](#release-5-1587-rooms-with-their-own-targets-priority-in-use-and-blower-balancing).

The storage shape above is chosen so each of these adds fields to a room entry without a migration.
