# Room sensors and per-room demand (R3a, Issue #1353)

Part of 1.0 Release 3 (#1353), placed next, ahead of Release 2 (#1545); partly satisfies #1503. Owner approved the
design on 2026-12-03. This spec is the contract later PRs build on.

**Purpose.** A zone can list up to 10 extra temperature sensors ("rooms"). Each room will get an output that says
whether it needs heat or cooling, so occupants can trim registers by hand or drive their own damper automations.
**Climate Advisor never commands dampers or registers** (HA Boundary Rule, `claude.md`); it only publishes demand.
Room readings do not enter control, learning, the sleep offset loop or recalibration in R3a.

## Status

| PR | Scope | State |
|---|---|---|
| 1 | Storage, Configure → Rooms (list/add/edit/delete, validation, 17 languages), docs row | **shipped in 0.9.126** |
| 2 | Pure decision module `room_demand.py` (strict typed) plus decision-table unit tests (°F and °C, hysteresis, dwell, stale) | **shipped in 0.9.127** |
| 3 | Coordinator wiring (listeners, latch, chart_log) and the two entity types, real-HA tests (create, remove, translate, unavailable, observe-only), a simulation scenario showing no chatter | planned |
| 4 | README entity table and example automations; quality-scale notes; a "Balancing manual registers" guide (see below) | planned |
| 5 | Rooms panel in the Climate Advisor dashboard: per-room performance and register/airflow advice, display only (see below) | planned |

## Owner decisions (2026-12-03)

| # | Decision | Door |
|---|---|---|
| Q1 | Per room: one ENUM status sensor (`heat_needed` / `cool_needed` / `satisfied`) plus a numeric signed-delta sensor, disabled by default | one-way |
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
- **Saving needs no reload in PR 1:** nothing reads the rooms yet, so the rooms steps call
  `_commit_section(..., reload_needed=False)`: the entry is written, the running zone is not reloaded and no
  `reload_needed` repair is raised. **PR 3 must switch this to `reload_needed=True`** once the coordinator reads the
  list (or rebuild its listeners on an entry update).
- **Diagnostics:** the zone's `config` block shows the rooms (names and sensor ids) unredacted once the zone has
  reloaded, the same as TOU schedule names and every other entity id in that block.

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
temperature class) leaves the stored room as it is. PR 3 must tolerate such rooms (for example by keeping their
output, or marking them unavailable with a reason), never fail setup on them.

## Decision rules (PR 2, as built: `room_demand.py`)

Pure, strict-typed, no Home Assistant imports, no I/O; time is passed in. Internal °F throughout. PR 3 reads a
room sensor with `temperature.read_sensor_state_f(state, unit)` (it parses HA state strings, rejects unavailable and
non-finite values, and converts °C/K to °F); `room_demand.numeric_temperature_f` accepts only real numbers and
rejects numeric strings, so it is not a substitute. The margins are °F deltas (0.5 °F is about 0.28 °C, displayed as
0.3 °C; no Celsius maths happens in the decision, so °C and °F rooms at the same real temperature always agree).
Constants live in `const.py` (`ROOM_ENTER_MARGIN_F`, `ROOM_RELEASE_MARGIN_F`, `ROOM_MIN_HOLD_MINUTES`,
`ROOM_STALE_MINUTES`, the last aliasing `REMOTE_OFFSET_FRESHNESS_MINUTES`).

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
| Unavailable | sensor unavailable, non-numeric (None, text, bool, NaN, infinity), no usable band, or last seen more than 120 min ago (exactly 120 min is still fresh) → `unavailable`, `delta_f` None, latch reset (the next reading starts fresh, no hold). A missing or incomparable `last_seen` (not a datetime, naive against aware) counts as fresh, like `is_sensor_stale` |
| Delta | `delta_f` = signed distance outside the band now: negative below low, positive above high, 0.0 inside; unrounded; always against the band in force, not the latch |
| Band change mid-latch | the latch is re-evaluated against the new band (an away/vacation context switch); the minimum hold still applies |

Helpers for PR 3: `offset_from_main(room_f, main_f)` (room − main, None if either is not a number),
`state_translation_key(state)` (the state name for the three real states, None for `unavailable`),
`band_edges(band)` and `band_delta_f(temp, low, high)`. The coordinator owns the latch and feeds it back on the
next call. PR 3 notes: show the delta with `temperature.convert_delta` / `display_delta` (never `to_fahrenheit`, which would add 32); a single unavailable blip resets the latch, so PR 3's no-chatter simulation must include a blip. Nothing reads this module yet: no entity, listener, option or user-visible string changed in 0.9.127.

## Entities (PR 3, planned)

- `sensor.<zone>_<room>_comfort_demand`: ENUM device class, translated states, unique id
  `<entry_id>_room_<uuid>_demand`, on the zone device.
  - Attributes: `source_entity`, `temperature`, `target_low`, `target_high`, `delta`, `offset_from_main`,
    `band_context`, `zone_hvac_action`, `automation_enabled`.
- `sensor.<zone>_<room>_comfort_delta`: signed °F/°C distance outside the band (0 inside); disabled by default; no
  temperature device class (avoids HA's -32 unit-conversion offset on a delta); unit set explicitly.
- Updated on room-sensor state changes (event listener), on band-context changes and on each cycle; written only
  when something changed.
- Stale-entity cleanup when a room is deleted.

## Owner additions (2026-12-03)

**PR 4 docs: "Balancing manual registers" guide.** A per-room imbalance template sensor (`offset_from_main`, only
while heating or cooling), a 7-day `statistics` mean, a dashboard card ranking rooms with "open more / close a bit"
hints, and an optional weekly digest automation; the same for cooling, with the advice reversed.

**PR 5 (new): Rooms panel in the CA dashboard** (display only, two-way door): per zone, each room's performance and
a register/airflow recommendation to even out heating (and cooling).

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

## Not in R3a

- Room readings in control, learning, the sleep offset loop or recalibration.
- Steering and the bedroom migration (R3c); balancing advice (R3b); per-room ranges, priority and scores (R5).

## Roadmap after R3a

- **R3b, balancing advice** (its display half is PR 5 above): each room's offset from the main sensor, sampled every 5 min only while `hvac_action`
  is heating or cooling, kept per season; ranked suggestions (never "fully close", at most two at a time).
- **R3c, steering and the bedroom migration:** per-entry "drives" (heat/cool/both) and "when" (always, schedule,
  sleep window, occupancy); generalises the #1194 outer loop; the bedroom sensor becomes one entry; zone-level
  "steering active" / "dampers fully open" entities and the blueprint.
- **R5, rooms with their own ranges (#1587):** an optional own range and priority per entry, occupancy in-use/idle
  (idle = comfort ±2 °F), per-room comfort scores, away/vacation ignore rooms.

The storage shape above is chosen so each of these adds fields to a room entry without a migration.
