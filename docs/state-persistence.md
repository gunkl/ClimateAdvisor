<!-- Nav: ← [02-ARCHITECTURE-REFERENCE.md](02-ARCHITECTURE-REFERENCE.md) | → [state.py](../custom_components/climate_advisor/state.py) | ↔ [v4 Shadow](v4-shadow-spec.md) -->

# State Persistence — Architecture Brief (Tier 2)

## Anchors

| Question | Short answer | → Full answer |
|---|---|---|
| Where do the prediction-engine-v4 shadow files live, are they in the learning file, and what happens on rollback? | Three entry-scoped files (`climate_advisor_v4_archive_<id>.json`, `..._v4_model_<id>.json`, `..._v4_backtest_<id>.json`), all in `ENTRY_SCOPED_FILES` and deleted with the zone; the model is NOT in `LearningState`, and learning load ignores unknown keys, so a rollback cannot reset learning. | [v4 Shadow Spec](v4-shadow-spec.md#rollback-safety) |
| Where do the radiator / underfloor (emitter) shadow files live? | Two entry-scoped files written only for a zone whose `heating_system` is radiators or underfloor (`climate_advisor_emitter_archive_<id>.json`, `..._emitter_model_<id>.json`), both in `ENTRY_SCOPED_FILES` and deleted with the zone; not in `LearningState`, so a rollback ignores them. | [Emitter shadow files](#emitter-shadow-files) |
| Where does a second thermostat's learning live (Issue #1546, part 2)? | One entry-scoped file, `climate_advisor_sources.json` (`SOURCE_LEARNING_FILE`, `<entry_id>`-scoped, in `ENTRY_SCOPED_FILES`, deleted with the zone), written only for a zone with a second thermostat: `{"v": 1, "runs": {"runs", "since", "seen", "gaps"}, "second": {"climate_entity", "v4", "emitter"}, "both", "last_fit", "last_fit_error", "fit_attempt_at"}` (`runs` holds each source's runs; `gaps` the stretches with no observation, such as Home Assistant being down). The main source's files are unchanged, so a rollback ignores it. | [02-ARCHITECTURE-REFERENCE.md](02-ARCHITECTURE-REFERENCE.md) |
| How are the large stores laid out on disk, and can an older release read them (Issue #1730)? | One element per line, plain JSON, written by `store_json.py` (orjson; stdlib `lossless=True` for NaN-bearing stores). Older releases read it unchanged; no migration. | [Large store layout](#large-store-layout-issue-1730) |
| What file does operational state persist to, and where is the path defined? | `climate_advisor_state.json` in the HA config root; path assembled from `STATE_FILE` constant in `const.py`. | [Scope](#scope) |
| How does state survive HA restarts without corruption from a mid-write crash? | Atomic write: serialize to a uniquely-named `.tmp` file in the same directory, then `os.replace()` to rename it over the target. The original is never modified until the new file is complete. | [Atomic Write Pattern](#atomic-write-pattern) |
| What happens to a zone's files when the zone is deleted, reloaded or unloaded? | Deleted: `async_remove_entry` (`__init__.py`) deletes the zone's state, learning, chart log, forecast archive, AI investigation history (#1415) and three v4 shadow files (archive, model, backtest) and its `weather_entity_not_found_<id>` / `reload_needed_<id>` Repairs issues. Reloaded or unloaded: nothing is deleted. | [Zone removal cleanup](#zone-removal-cleanup) |
| What happens when the state file has a mismatched version or is malformed? | `load()` logs a WARNING and returns an empty dict — the coordinator starts fresh rather than attempting partial migration. | [Version Guard](#version-guard) |
| Where does LearningState (thermal model, records, suggestions) persist, and is that this module's responsibility? | `LearningState` persists to `climate_advisor_learning.json` and is owned entirely by `LearningEngine` in `learning.py`. `state.py` does not touch that file. | [Scope](#scope) |
| What is STATE_VERSION and when does it change? | Currently `1`. It is compared on load; any mismatch discards the file and starts fresh. It must be incremented whenever the state dict schema changes in a breaking way. | [Version Guard](#version-guard) |
| What is the `temp_unit` key in the state file and what does it do? | A top-level key (config unit at save time) written by the coordinator's `_build_state_dict`. On any restore (Issue #1360), a differing string value discards pending thermal observations, `kept_forecast` and `pred_archive` (and, on a same-day restore, temp history and `classification`); a missing key changes nothing. Older loaders ignore it (checks `version` only). | [temp_unit key and restore rule](#temp_unit-key-and-restore-rule-issue-1015) |
| What survives a restart that comes back on a later day, e.g. an overnight outage (Issues #1349, #1354-#1360)? | Everything that is not "today's" data: observe-only, `automation_state` (grace/fan/override re-arms), backfill run-once flags, kept forecast, `pred_archive` (pruned to 7 days), the event log, restart-cause classification, investigation reports and the unit-change check. Same-day only: classification, temp history, today's record, briefing state, occupancy mode and away-since. | [Restore across the date boundary](#restore-across-the-date-boundary-issues-1349-1354-1360) |
| Does Vacation/Away already on when HA starts take effect immediately (Issue #1354)? | Yes. `async_setup()` syncs the live occupancy toggles into the engine at once (no 15-minute away grace) and starts counting away minutes; the setback reaches the thermostat through the normal plan application at the end of the startup window. | [Restore across the date boundary](#restore-across-the-date-boundary-issues-1349-1354-1360) |

## Scope

**Owns:**
- `StatePersistence` class: atomic load and save of the coordinator's operational state dict to `climate_advisor_state.json`
- Temp-file lifecycle: creation, rename, and cleanup of `climate_advisor_state_*.tmp` files
- Version guard on load: reject files whose `version` field does not match `STATE_VERSION`
- `delete()`: removes the state file and any leftover temp files. **Not called anywhere in production** (an earlier version of this page said `async_unload_entry` called it; it never did). Zone removal uses `storage_paths.remove_entry_scoped_files()` instead, because `delete()`'s `climate_advisor_state_*.tmp` glob would also remove another zone's in-flight temp file — see [Zone removal cleanup](#zone-removal-cleanup)

**Explicitly does NOT own:**
- `LearningState` — lives in `learning.py`; persists to `climate_advisor_learning.json` via `LearningEngine`
- The chart log (`climate_advisor_chart_log_<entry_id>.json`, [chart-log-spec.md](chart-log-spec.md)) and the forecast archive (`climate_advisor_forecast_archive_<entry_id>.json`, Issue #1230 R0, [forecast-archive-spec.md](forecast-archive-spec.md)) - separate entry-scoped files with their own persistence contracts. Both are deleted with the zone's other files when the config entry is deleted ([Zone removal cleanup](#zone-removal-cleanup))
- The prediction-engine-v4 shadow files (Issue #1230 R1): `climate_advisor_v4_archive_<entry_id>.json` (first-write-wins 1/4/12/24 h and 2/3/5-day predictions, `v4_archive.py`, hourly-throttled save plus a flush at unload with one retry), `climate_advisor_v4_model_<entry_id>.json` (the fitted model, hidden-node state, last fit and, since R6, the nightly night-strategy `night_validation` record, the `unusable_fit` record and, since Issue #1722, `fit_attempt_at`, the wall-clock start of the last fit or night replay that keeps a restart from refitting at once; `V4ModelStore`) and the read-only `climate_advisor_v4_backtest_<entry_id>.json` published by `tools/predict_backtest.py`. The model is deliberately NOT in `LearningState`: a rollback to a release without those fields would make `LearningState(**data)` reject the learning file and reset it. Current releases also ignore unknown learning-file keys on load (logged once at INFO; WARNING when no known field is present). All three are listed in `ENTRY_SCOPED_FILES` and deleted with the zone
- The radiator / underfloor (emitter) shadow files (Issue #1775, phase 2): `climate_advisor_emitter_archive_<entry_id>.json` and `climate_advisor_emitter_model_<entry_id>.json`; see [Emitter shadow files](#emitter-shadow-files). Created only for a zone whose `heating_system` is radiators or underfloor.
- The schema of the state dict — the coordinator (`coordinator.py`) is responsible for what keys are written and read
- Nothing else — file permissions (`0o600` via `os.chmod` after `os.replace()`, guarded by `hasattr(os, "chmod")` for cross-platform safety) ARE set by this module; see Invariants
- Migration logic — version mismatches are handled by discarding and starting fresh; no field-level upgrade path exists in `state.py`

## Responsibilities

- Provide `load() -> dict`: read `climate_advisor_state.json`, validate it is a JSON object, enforce `STATE_VERSION`, return `{}` on any failure
- Provide `save(state: dict)`: inject `version`, serialize to JSON, write atomically via `.tmp` + `os.replace()`
- Provide `delete()`: remove the state file and any orphaned `.tmp` files from the same directory
- Log `WARNING` for non-fatal failures (corrupt file, wrong version) and `ERROR` for write failures

## Interfaces

```python
class StatePersistence:
    def __init__(self, config_dir: Path) -> None: ...

    def load(self) -> dict[str, Any]:
        """Load state from disk. Returns empty dict on missing or corrupt file."""

    def save(self, state: dict[str, Any]) -> None:
        """Write state to disk atomically. Mutates state in place to add 'version'."""

    def delete(self) -> None:
        """Remove state file and any leftover .tmp files."""
```

| Symbol | Caller(s) | Purpose |
|---|---|---|
| `StatePersistence.__init__` | `ClimateAdvisorCoordinator.__init__` | Constructed once with the HA config directory path |
| `StatePersistence.load` | `_async_save_state` (coordinator, on startup) | Restore coordinator state after HA restart |
| `StatePersistence.save` | `_async_save_state` (coordinator, periodic + on change) | Persist operational state to survive restarts |
| `StatePersistence.delete` | _(none — not called in production)_ | Zone removal goes through `remove_entry_scoped_files()` instead |

## Zone removal cleanup

Added in 0.9.1 (Issue #1230 R0 follow-up). Occupant view: deleting a zone leaves nothing of it behind: no state,
learning, chart log or forecast archive file in the config dir (several MB per zone on an SD card), and no Repairs
card offering to "fix" a zone that no longer exists. Before 0.9.1 every one of these stayed forever.

- **When:** only `async_remove_entry` (`__init__.py`), which HA calls on deletion, after `async_unload_entry` has
  run the final save. A reload or settings save (unload + setup) never deletes anything.
- **Files:** `storage_paths.remove_entry_scoped_files(config_dir, entry_id)`, run in the executor, deletes the
  entry-scoped name of each base in `const.ENTRY_SCOPED_FILES` (`STATE_FILE`, `CHART_LOG_FILE`,
  `LEARNING_DB_FILE`, `FORECAST_ARCHIVE_FILE`, `V4_ARCHIVE_FILE`, `V4_MODEL_FILE`, `V4_BACKTEST_FILE`, `EMITTER_ARCHIVE_FILE`, `EMITTER_MODEL_FILE`, `INVESTIGATION_REPORTS_FILE`). Never another zone's file, never a legacy unscoped file (it may still
  belong to an entry that has not migrated), and nothing for a falsy `entry_id` (that would resolve to the shared
  unscoped names). Leftover `.tmp` files are not removed: their `mkstemp` names cannot be tied to one zone. A missing
  file is skipped; an `OSError` on one file is logged at WARNING and the rest are still deleted; one INFO line lists
  what was deleted. Never raises into the removal.
- **Repairs:** the zone's two entry-scoped persistent issues, `weather_entity_not_found_<entry_id>` and
  `reload_needed_<entry_id>`, are deleted. Domain-wide issues (`zone_resolution_ambiguous`) keep their own lifecycle
  in `async_unload_entry`.
- **Guard:** `tests/test_zone_removal_cleanup.py::test_every_entry_scoped_file_in_the_package_is_cleaned_up` fails if
  any `resolve_entry_scoped_path()` caller in the package uses a base name missing from `ENTRY_SCOPED_FILES`, so a new
  per-zone file cannot be forgotten. Real HA: `tests_ha/test_zone_removal_cleanup.py` (deletion removes files and
  Repairs issues and keeps other zones' and legacy files; reload and unload keep them).

## Data Structures

`StatePersistence` itself holds no domain data — it is a pure I/O adapter. The state dict it serializes is assembled by the coordinator. Its on-disk format is:

```json
{
  "version": 1,
  "<coordinator-key>": "<value>",
  "..."
}
```

**File:** `{hass.config.config_dir}/climate_advisor_state.json`
**Constant:** `STATE_FILE = "climate_advisor_state.json"` (defined in `const.py`)
**Format:** UTF-8 JSON, 2-space indent
**Serialization fallback:** `default=str` — non-serializable values (e.g., `datetime`) are coerced to strings rather than raising

### Large store layout (Issue #1730)

One whole-file `json.loads`/`json.dumps` of a 3-9 MB document is a single C call that holds the GIL for 84-230 ms on x86 (several times that on a Pi), and an executor thread does not release it ([claude.md Thread-Safety, second form](../claude.md)). The large stores therefore write and read through `custom_components/climate_advisor/store_json.py` (orjson, hass-free): **one element per line** (`dumps(obj, depth=N)` puts one member per line in every large or container-holding dict/list above nesting level `N`), so each call holds the GIL about 0.02 ms and the loop thread runs between elements.

- **Format unchanged.** The file is plain JSON; only the newlines moved. `json.loads`, and so every older release, reads it. `store_json.loads` reads a one-line file from an older release (whole, by orjson) as well as the new layout; an unrecognised layout or one holding `NaN`/`Infinity` tokens is read whole, by orjson and then the stdlib. No migration, no version bump, rollback safe.
- **NaN rule.** orjson writes NaN/Infinity as `null` (and non-ASCII as UTF-8). A store passes `lossless=True` (stdlib encoding, `NaN` tokens, still one element per line) when its readers would not all accept `null` where a NaN could be stored.
- **Stores.** orjson: v4 archive (`depth=3`, one slot per line), cycle store (one cycle per line), forecast archive (one snapshot per line), chart log (one row per line). stdlib `lossless=True`: the learning state (`climate_advisor_learning.json`) and the worker pipe (`process_offload`, `depth=3`; a job sees the same floats in a worker as in a thread). The small v4 model file and the state file keep plain `json`.
- **CycleStore decode (Issue #1730).** `cycle_store._decode` has a fast path that builds a cycle's samples directly from the columns; values past `_FAST_LIMIT` and version 1 files take the original `_compact` path. The stored format is unchanged and the decoded cycles are identical.

### Emitter shadow files

Issue #1775 (phase 2), shadow only; the model is in [predictor-emitter-spec.md](predictor-emitter-spec.md). Written only when the zone's `heating_system` option is `radiators` or `underfloor` (a forced-air zone, and any entry from before the option, never loads, writes or creates them). Both are in `ENTRY_SCOPED_FILES`, so they are deleted with the zone. Neither is part of `LearningState` or the state file: a rollback to a release that does not know them just ignores them.

- `climate_advisor_emitter_archive_<entry_id>.json` (`EmitterArchive` in `emitter_archive.py`, a `V4Archive` with its own file): what the emitter model said 1/4/12/24 h ahead for the reading Climate Advisor uses (`"_ca"`), first write wins, same retention and hourly-throttled save plus a flush at unload.
- `climate_advisor_emitter_model_<entry_id>.json` (`EmitterModelStore`): `{"v": 1, "model", "mass_f", "emitter_f", "state_at", "last_fit", "last_fit_error", "fit_attempt_at", "scores"}`. Every key is read with `.get`; `v` is written and never checked, so a later release may add keys. A missing, corrupt or odd file loads as "no model" and the next nightly fit (or the first one after startup) rebuilds it. `scores` is `emitter_scores.compute_scores`: per lead (1, 4, 12 h) the emitter's, v4's and "no change" mean absolute error and the two models' bias on the same points, the 1 h bias in the 2 hours after a heating run starts and stops, and the heating days seen against the 14 the promotion criteria ask for.

Switching `heating_system` back to forced air leaves both files on disk, unloaded and untouched, until the zone is removed or the option is switched back to radiators / underfloor, which loads the old archive and model again.

Both are blocking `load` / `save` (executor only), atomic (tempfile + `os.replace`), `0o600` on non-Windows, and neither raises. The fit runs in a worker process (`process_offload` job `emitter_fit`) under the same domain-wide fit lock as v4's.

### Version Guard

`STATE_VERSION = 1` (module-level constant in `state.py`). On `load()`:
- If the file does not exist: return `{}`
- If the JSON is not a dict: log WARNING, return `{}`
- If `data["version"] != STATE_VERSION`: log WARNING with both versions, return `{}`

There is no migration path in `state.py`. Any breaking schema change requires bumping `STATE_VERSION` and accepting that existing state is discarded on first load.

### Atomic Write Pattern

`save()` sequence:
1. Inject `state["version"] = STATE_VERSION`
2. Serialize to JSON string (fail fast: log ERROR and return if serialization fails)
3. `tempfile.mkstemp(dir=same_dir, prefix="climate_advisor_state_", suffix=".tmp")` — unique temp file in the same directory ensures `os.replace()` is atomic on POSIX (same filesystem)
4. Write serialized JSON to the temp fd via `os.fdopen`
5. `os.replace(tmp_path, state_path)` — atomic rename; original file untouched until this line succeeds
6. On `OSError` at step 4 or 5: log ERROR, attempt `os.unlink(tmp_path)` (suppressed if that also fails)

### `temp_unit` key and restore rule (Issue #1015)

The schema belongs to the coordinator, but one key has restore-time semantics worth recording here. `_build_state_dict` adds a top-level `"temp_unit"` (the configured unit, `"fahrenheit"` or `"celsius"`, at save time). The options flow does **not** reload the integration (`_commit_section()` only writes the config entry and raises a `reload_needed` Repairs issue, Issue #573); the new unit applies after a Repairs "Fix", a manual reload or an HA restart. The running coordinator's config is fixed for its lifetime and no save path writes a new unit first, so the saved `temp_unit` is always the unit the coordinator was *running with* (the old unit when a change is pending). On a reload `async_shutdown()` saves it; on an HA restart `async_shutdown()` is not called, and since 0.9.8 the STOP write task (`_persist_on_ha_stop`, below) saves the state file, still in the old unit the coordinator was running with.

On **any** restore (`async_restore_state`, before the date gate, Issue #1360), the coordinator computes one boolean `unit_changed` = `saved_unit` is a `str` **and** differs from the current configured unit, and applies it to the restores below. Before #1360 the check ran only on a same-day restore, so a unit switch that coincided with an overnight outage let old-unit kept forecast and `pred_archive` through. On a cross-day restore only `kept_forecast` and `pred_archive` are affected; `temp_history` and `classification` are not restored across days anyway.

| Section | Restored when unit unchanged | When `unit_changed` |
|---|---|---|
| `temp_history` (outdoor + indoor) | yes | **dropped** (may include samples taken while the configured unit disagreed with the provider's) |
| `pred_archive` | yes | **dropped** |
| `kept_forecast` (Issue #1359) | yes | **dropped** |
| `classification` | yes (bridge until first cycle) | **dropped** (recomputed on first cycle) |
| learning data | yes | **kept** (no in-flight thermal observation is persisted, so none can span the switch; Issue #1437 retired the dropped `pending_observations` key) |
| `today_record`, briefing, `automation_state`, occupancy, flags | yes | **kept** |

`temp_history`, `classification` and `today_record` are same-day only, so they exist here only on a same-day restore.

The restore converts nothing (history is internal °F); the discard rule fires on any unit change and cannot tell bad samples from good, so it also drops good pre-switch samples (harmless; buffers refill on the next polls).

A WARNING and a `unit_changed` event (persisted event log) are emitted. WARNING: `Temperature unit changed since last run: same-day readings discarded from=<saved_unit> to=<current_unit> dropped_outdoor=<n> dropped_indoor=<n> dropped_pred_archive=<n> dropped_classification=<True|False>`. Event payload: `from`, `to`, `dropped_outdoor`, `dropped_indoor`, `dropped_pred_archive`, `dropped_classification` (before 0.9.8 also `dropped_pending_observations`, retired by Issue #1437). A missing or non-string `temp_unit` is a no-op, so existing installs and the first upgrade to 0.7.83 behave as before (a unit change on that same restart is not detected). `STATE_VERSION` is unchanged: the key is additive, the loader checks only `version`, and older code ignores it, so the change is **downgrade-safe**. Not repaired: chart-log entries and learning/thermal records written while the unit was wrong.

See [temperature-conversion.md](temperature-conversion.md#unit-change-handling-issue-1015).

### Restore across the date boundary (Issues #1349, #1354-#1360)

The person in the home expects a restart, including an overnight outage that comes back after midnight, to change nothing they set or relied on: observe-only stays off, a running grace period or fan hold still expires on time, and the activity report still shows what happened before the outage. Before this rule, `async_restore_state()` returned early ("starting fresh") when the state file's `date` was not today (the Issue #10 design: same-day state = full restore), which silently dropped all of that.

**Rule: the date gate guards only data whose meaning is "today".** That is what `_async_end_of_day()` resets at 23:59 plus today's classification. Everything time-stamped, self-expiring, run-once or the occupant's own setting is restored on any restart. Yesterday's `DailyRecord` recovery (the state file's `date` is exactly yesterday: recover it to learning, then start fresh) is unchanged and stays exactly-yesterday.

Order in `async_restore_state()`: load the state file; load investigation reports (own file, before the `not state` return); if there is no state, still classify the restart (below) and return; yesterday recovery; the any-restart block (the event log is restored before `automation_engine.restore_state()`, so the `grace_started` row of a re-armed fan-off grace is kept, Issue #1362); **the date gate**; the same-day-only block. Below the gate the INFO line is `Restoring same-day state from <last_saved>`; on a cross-day restore the coordinator logs INFO `Persisted state is from <date> (today is <today>) — settings and history restored; today's plan starts fresh`.

| State key / data | Restored on | Issue | Why |
|---|---|---|---|
| `ai_stats`, `promise_stats`, `sensor_last_real_reading`, coordinator health fields | any restart | #81 (`ai_stats`), #1128 (`promise_stats`), #1181 (`sensor_last_real_reading`), #480 (health) | Counters and health, not "today's" plan |
| `automation_enabled` + engine `dry_run` | any restart | #1349 | The occupant's setting; losing it let CA command the thermostat after an overnight outage |
| `unit_changed` check (`temp_unit`) | any restart | #1360 | A unit switch that coincides with an outage must still discard old-unit pending observations, kept forecast and `pred_archive` |
| `automation_state` (engine `restore_state`: economizer/fan hints and HVAC recency (#835/#843), the `fan_off` manual grace (#1006), the fan-off hold (#1205) and the stashed fan manual-override re-arm (#1045); override, other grace and pause flags are still deliberately cleared, Issues #282/#327) | any restart | #1358 | Timestamps self-expire against `dt_util.now()`; without it a re-arm (#1006/#1045/#1205) was lost across midnight |
| Backfill run-once flags (8) + `last_solar_phase_fit_date` | any restart | #1355 | Run-once guards; losing them re-ran the backfills and wrote duplicate thermal observations |
| `kept_forecast` | any restart (dropped on unit change; hourly pruned of past hours, daily of days before today, Issue #1860) | #1359, #1860 | Time-stamped and self-expiring; keeps forecast continuity. Before #1860 past daily days came back too, so a weeks-old forecast stayed in use |
| `pred_archive` | any restart (dropped on unit change; pruned to the same 7-day expiry as the live archive) | #1359 | Time-stamped history feeding chart/accuracy; pruned on restore so an old file cannot resurrect expired entries |
| Event log (`_prune_event_log`) | any restart | #1357 | The activity report is the occupant's record of what CA did; it is time-stamped and pruned by age |
| Restart-cause classification, `system_restarted` event, `clean_shutdown` / `last_shutdown_kind` reset | every restore, **including no state file** | #1357 | The occupant should see that a restart happened; `recovered_events` is 0 when no state file existed |
| Investigation reports (own per-zone file, #1415) | every restore, before the `not state` return | #1356, #1415 | Separate file, not tied to the state file's date or existence. `climate_advisor_investigation_reports_<entry_id>.json`; the first load after the upgrade splits the old shared file into every configured zone (each gets the full list: entries have no zone tag), under a process-wide lock, then removes it (kept if the zone list is unavailable or a write failed; a corrupt shared file is removed with a WARNING) |
| Vacation/Away toggles | applied at `async_setup()`, not restored | #1354 | See below |
| `classification` (+ `classification_fetched_at`) | same-day only | #10 | "Today's" day-type; recomputed on the first cycle |
| `temp_history` (+ #540 peak mirror) | same-day only | #10 | Buffers of today's readings; yesterday's would pollute today's trend |
| `today_record` | same-day only | #10 | Today's `DailyRecord` in progress; reset at 23:59 |
| `briefing_state` | same-day only | #10 | Today's briefing sent/pending |
| `occupancy_mode` (+ `set_occupancy_mode` bridge until `async_setup`) | same-day only | #28 (persisted), #85 (engine sync) | Superseded by the live toggles at setup (#1354); not trusted across a day |
| `occupancy_away_since` | same-day only | #28 | Away-minute accounting for today |

Vacation/Away (Issue #1354): the person who left on vacation and whose house restarted expects the setback at once, not after a 15-minute away grace. `async_setup()` computes the mode from the live occupancy toggles, syncs it into the engine with `set_occupancy_mode()` (the live toggles win over a restored mode; INFO `Occupancy at startup: engine <old> -> live toggles <new>` when they differ), and, when the mode is not home/guest and `occupancy_away_since` is unset, starts counting away minutes. It does not start the away timer or call `handle_occupancy_away/vacation()`: the setback reaches the thermostat through the normal plan application at the end of the startup coalescing window, like every other plan command after a restart. The engine's `_away_setback_pending` (Issue #1433, True only while an away timer runs) is memory-only, so after a restart it is False and nothing waits.

Restart classification (Issue #1357, `_classify_restart_and_mark()`): `version_changed`, then reload / `user_restart` / `unknown` cause, then a `system_restarted` event with `recovered_events` = number of events restored into the log, then the `clean_shutdown` reset. It now runs on every restore, so a first run or a deleted/corrupt state file still emits `system_restarted` (with `recovered_events` 0 and the cause derived as before), and a cross-day restart reports the events it recovered. See [activity-report-table.md](activity-report-table.md).

### Persisted end instants are UTC (Issue #1199)

`automation_state.grace_end_time`, `fan_off_hold_until` and `fan_override_until` are ISO-8601 strings of **UTC** instants (`2026-11-01T09:01:30+00:00`), written from datetimes built by `time_utils.instant_after()`. Before #1199 they were local wall-clock plus a timedelta with a local offset (`2026-11-01T02:01:30-08:00`), which is one hour wrong when the span crosses a daylight-saving change. Restore reads either form with `datetime.fromisoformat()` (a `fan_off_hold_until` / `fan_override_until` string with no offset is read as UTC; `grace_end_time` has always been written with an offset and gets no such fallback), computes the remaining time against `dt_util.now()` as a true instant, and re-arms through the normal grace start, so the new string is UTC. A restart that restores a string written by the old code is wrong by at most the original one-hour DST error, once; no migration is needed. Displays convert with `dt_util.as_local()`.

## Invariants

1. **The original state file is never partially overwritten.** All writes go to a `.tmp` file; only `os.replace()` makes the new content visible.
2. **`load()` never raises.** All `json.JSONDecodeError` and `OSError` exceptions are caught; the method always returns a `dict`.
3. **`save()` never raises.** All exceptions are caught and logged; callers do not need try/except around `save()`.
4. **Version is always written by `save()`, never by the caller.** The coordinator passes a state dict without a `version` key; `save()` injects it.
5. **No leftover `.tmp` files after `delete()`.** `delete()` globs for `climate_advisor_state_*.tmp` and removes all matches.
6. **File permissions are set.** After `os.replace()`, `save()` calls `os.chmod(str(self._path), 0o600)` (guarded by `hasattr(os, "chmod")`, so it's a no-op on platforms without it, e.g. Windows) — satisfying the CLAUDE.md security rule requiring `0o600` on persisted state files. Fixed in Issue #384 (v0.4.53); this section previously described a gap that no longer exists — verified directly against `state.py` during the 2026-09-16 documentation staleness audit.
7. **Additive coordinator keys do not bump `STATE_VERSION`.** `temp_unit` (Issue #1015) is read defensively (type-checked, missing = no-op) so older and newer code can share one file.
8. **Every persisted key is classified any-restart or same-day.** A new coordinator state key must be placed deliberately in the table in [Restore across the date boundary](#restore-across-the-date-boundary-issues-1349-1354-1360): restored above the date gate if it is time-stamped, self-expiring, run-once or the occupant's own setting; below it only if its meaning is "today". Adding it below the gate by default re-creates the Issue #1349 family of bugs.

### What a real HA restart saves (Issues #1434, #1438)

HA unloads config entries only on a reload or removal, never on a restart, so `async_shutdown()` does not run on a deploy, an update or a manual restart (the live log on 2026-11-07: 63 `ha_stop` shutdowns against 2 `unload`). The `EVENT_HOMEASSISTANT_STOP` listener's single write task, `_persist_on_ha_stop()`, therefore saves what the unload path saves. The steps run in this order, each guarded on its own:

1. Flush the in-progress session's runtime into today's record (`day_record.flush_runtime(day_record.session_mode)`), then save the state file.
2. Save the chart log.
3. Flush the prediction files (`_flush_prediction_files`: among them the v4 archive and model file, `V4Live.flush`).
4. Write the restart-cause diagnostics (learning file).

It is idempotent with `async_shutdown()`: the flush resets the on-since time to now, so a later flush (a reload, a second stop) adds only the seconds since. `async_shutdown()` now also saves the chart log, through the same `_persist_runtime_and_state` / `chart.persist` helpers. Pinned by `tests_ha/test_stop_persists_1434_1438.py` (STOP with no unload, then restore) and `tests/test_stop_persists_1434_1438.py` (no double count).

Audit of every store (#1438), verdict for a real restart before 0.9.8:

| Store | Saved when | Restart lost data? | Now |
|---|---|---|---|
| State file (`climate_advisor_state_<id>.json`: today's record, promise stats, v3 `pred_archive`, engine state) | every successful cycle and at many event sites | yes: the minutes of a run in progress (`day_record._hvac_on_since` is not persisted; the startup late start re-seeds it), plus anything changed since the last cycle | saved by the STOP task after the runtime flush |
| Chart log | after each 30-minute poll row and the `hvac_action_change` row | yes: `classification_change`, `occupancy` and `override` event rows appended since the last save (on a reload too) | saved by the STOP task and by `async_shutdown()` |
| v4 archive and model file (hidden-node mass state) | at most hourly, and on unload | yes: up to an hour (#1423) | flushed by the STOP task |
| Learning file | right after each change (`learning.save_state` at every mutation site) and by the diagnostics write | no | unchanged (the STOP task's diagnostics step writes it as before) |
| Learning file `pending_observations` (in-flight thermal observations) | never (no writer) | lost on both paths, not a restart-only gap: tracked as #1437, a design decision | unchanged |
| Forecast archive | right after each `record()` that changed it | no | unchanged |
| Night-strategy evidence (`night_validation`, in the v4 model file) | right after the replay (`V4Live.store.save`) | no | also covered by the v4 flush |
| v4 fit attempt stamp (`fit_attempt_at`, in the v4 model file, Issue #1722) | before each fit or replay starts (`V4Live._persist_attempt`) | no: a restart, even one during a fit, seeds the 6 h retry throttle from it | unchanged |
| v4 backtest file | never by the integration (written by `tools/predict_backtest.py --publish`) | no (read-only) | unchanged |
| Per-zone investigation reports (#1415) | right after each report is stored | no | unchanged |
| Operation-timeline latch | not persisted on either path (rebuilt from the live plan each cycle) | no data to lose | unchanged |
| Promise journal | in memory only (a rolling window); its counters (`promise_stats`, the last 30 days in per-day buckets, Issue #1490) are in the state file | the window is transient by design; the counters were up to one cycle stale | the counters are saved with the state file |

### Not persisted: the memory of CA's own setpoint writes (Issue #1232)

`AutomationEngine._own_setpoint_writes` (entity, attribute, value, time, Context id of each setpoint CA wrote, kept 180 s so a late thermostat echo is recognised) is deliberately transient. It lives 180 s and is only about to be compared with a thermostat report that is itself a reaction to a write made moments ago; a restart ends both, and the startup coalescing window already suppresses override detection for the first 5 minutes after a restart (Issue #1235). Persisting it would add a state-file field, a version question and a stale-entry risk for no occupant benefit. No `STATE_VERSION` change.

The same holds for the late-echo record (Issue #1862): `AutomationEngine._unanswered_own_setpoints` (the writes of CA's latest setpoint call per thermostat, waiting for the thermostat to show them, no window), `_setpoint_rejected_seq` and `SourceRouter._unanswered_mode`. A write sent before a restart that the thermostat shows after it lands inside the startup coalescing window (not detected by design), and CA writes the plan again when that window ends, which starts a new record.

## Disclosure Path

← Tier 1 parent: [02-ARCHITECTURE-REFERENCE.md](02-ARCHITECTURE-REFERENCE.md) (see "Integration Version" and "Coordinator State Listeners" sections)
→ Tier 3 specs: none yet authored — candidates: `StatePersistence.save` atomic write contract, `StatePersistence.load` version guard contract
↔ Siblings: [docs/learning-engine.md (not yet written)] — `LearningEngine`/`LearningState` is the parallel persistence subsystem for the learning DB
