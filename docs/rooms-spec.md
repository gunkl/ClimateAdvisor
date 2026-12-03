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
| 1 | Storage, Configure → Rooms (list/add/edit/delete, validation, 17 languages), docs row | **shipped in 0.9.128** |
| 2 | Pure decision module `room_demand.py` (strict typed) plus decision-table unit tests (°F and °C, hysteresis, dwell, stale) | planned |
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

Menu entry `rooms`, right after Temperature Sources. Two steps, the TOU scheduler's list and edit pattern:

- `rooms` lists each room as "name — sensor" plus "+ Add a room". At 10 rooms "Add" is not offered and the form
  shows `rooms_max_reached`.
- `rooms_edit` adds or edits one room: **Room name** (`room_name`), **Temperature sensor** (`room_sensor`, a
  `sensor` entity picker filtered to temperature), and **Delete this room** (`delete_room`, editing only; deleting
  skips validation). A validation error keeps what was typed.

Validation (`rooms.py`, pure; the flow passes in live facts):

| Rule | Error |
|---|---|
| Name required after trimming | `room_name_required` |
| Name at most 40 characters (`ROOM_NAME_MAX_LENGTH`), one line (no control characters) | `room_name_invalid` |
| Name unique in the zone, ignoring case | `room_name_duplicate` |
| Sensor exists (a state, or an entity registry entry for a sensor that is offline now) | `room_sensor_not_found` |
| Sensor reads temperature: device class `temperature` (state or registry), or a numeric state in °F, °C or K | `room_sensor_not_temperature` |
| Not the zone's main indoor sensor (`indoor_temp_entity` while `indoor_temp_source` is `sensor` or `input_number`) | `room_sensor_is_main` |
| Not one of the thermostat's own temperature sensors (`indoor_temp.discover_companion_temp_sensors`), whatever the companion setting | `room_sensor_is_companion` |
| Not another room's sensor | `room_sensor_duplicate` |
| At most 10 rooms (the list hides "Add"; the edit step refuses an add past the cap) | `rooms_max_reached` |

The bedroom (sleep) sensor is allowed (Q7). A room saved earlier whose sensor later becomes the main sensor is kept;
PR 3 decides what such a room shows.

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
