<!-- Nav: ← [Architecture Reference](02-ARCHITECTURE-REFERENCE.md) -->

# Home Assistant Boundary Exceptions

This file tracks approved exceptions where Climate Advisor interacts with Home Assistant outside its own integration directory (`custom_components/climate_advisor/`). Each exception should be periodically reviewed and resolved when possible.

The standing allowed scope is in [claude.md, Home Assistant Boundary Rule](../claude.md#home-assistant-boundary-rule-critical) (Issue #1401). In short: `climate.set_hvac_mode` / `set_temperature` / `set_fan_mode` on the configured thermostat; the configured `notify` service and `notify.send_email`; `turn_on` / `turn_off` on the configured whole-house fan entity (`fan.*`, `switch.*` or an `input_boolean.*` on/off helper, Issue #1941; `input_boolean.turn_on` stays out of scope on every other helper); read-only `weather.get_forecasts` on the configured weather entity; `ai_task.generate_data` (Python helper `ai_task.async_generate_data`) on the chosen or preferred AI Task entity, with a read-only look at that entity's registry entry and subentry options (§3, Issue #1336); the Anthropic cloud API from the deprecated built-in Claude client, until it is removed; and, in the HA config root, the per-zone files listed in `const.py` `ENTRY_SCOPED_FILES` (the single source of truth; the AI investigation history is per zone since Issue #1415) and the temp files of their atomic writes. The services need no entry here; the config-root files keep §1 below for their risk and resolution history. Short-lived worker processes of the same Python interpreter for long pure-Python jobs are the exception in §4 (Issue #1722). Anything else outside the integration directory needs a new entry, approved by the owner.

## Anchors
| Question | Short answer | → Full answer |
|---|---|---|
| Which files may Climate Advisor write in the HA config root? | The per-zone files whose base names are in `const.py` `ENTRY_SCOPED_FILES` (state, chart log, learning DB, forecast archive, v4 archive/backtest/model, AI investigation history; each `<stem>_<entry_id>.json`, deleted with the zone). The old shared `climate_advisor_investigation_reports.json` is split into every zone once and removed (Issue #1415). `ENTRY_SCOPED_FILES` is the single source of truth; `tests/test_zone_removal_cleanup.py` fails if a per-zone file is missing from it. | [§1. Config-Root Data Files](HA-BOUNDARY-EXCEPTIONS.md#1-config-root-data-files) |
| Which HA services may Climate Advisor call? | `climate` (`set_hvac_mode`, `set_temperature`, `set_fan_mode`) on the configured thermostat, `notify` (configured service and `send_email`), `turn_on`/`turn_off` on the configured fan entity (`fan.*`, `switch.*` or an `input_boolean.*` helper, Issue #1941), read-only `weather.get_forecasts`, read-only `schedule.get_schedule` on the schedule helpers picked in the settings (owner-approved 2026-12-23, Issues #2004 and #2008), and `ai_task.generate_data` (through `ai_task.async_generate_data`) on the AI Task entity the owner picked, or HA's preferred AI Task entity when none is picked; nothing else in `ai_task`. Read-only: that entity's entity-registry entry and its config subentry options, for the limit check (owner-approved 2026-11-20, Issue #1336). The deprecated built-in Claude client still calls the Anthropic cloud API directly until it is removed. Nothing else. | [claude.md, Allowed scope](../claude.md#home-assistant-boundary-rule-critical), [§3. AI Task](#3-ai-task-generate-data-and-the-limit-lookup-issue-1336), [§7. Reading a schedule helper](#7-reading-a-schedule-helper-issues-2004-2008-and-891) |
| What is the resolution plan for the config-root data files? | Not urgent — current file-based persistence is already atomic/race-safe (Issue #493). Migration to HA's `Store` API is tracked as a future evaluation, not a fix for a known defect. See [Issue #779](https://github.com/gunkl/ClimateAdvisor/issues/779). | [§1. Config-Root Data Files](HA-BOUNDARY-EXCEPTIONS.md#1-config-root-data-files) |
| May Climate Advisor start a process (Issue #1722)? | Yes, one narrow kind, owner-approved 2026-11-26: a short-lived worker of the same interpreter (`sys.executable -I -B`) that runs an allowlisted function from Climate Advisor's own package. Stdin/stdout pipes only; no files (not even bytecode), no network, no HA calls; environment without secrets (`SUPERVISOR_TOKEN`, `*_TOKEN`, `*_KEY`, `*_SECRET`, `*_PASSWORD`, `*_PASSWD`, `*_PASS` removed); nice +10; killed on timeout, unload or HA stop; falls back to a thread if it cannot start. Nothing else may start a process. | [§4. Worker Processes](HA-BOUNDARY-EXCEPTIONS.md#4-worker-processes-for-long-pure-python-jobs-issue-1722), [Process Offload Brief](process-offload-brief.md) |
| Does the loop-lag probe touch Home Assistant (Issue #1730)? | It only reads `hass.loop.time()` and schedules one callback of its own with the raw `hass.loop.call_at`; it writes nothing and calls no service. Raw, not `async_call_later`, because lateness is measured against the loop's own monotonic clock. | [§5. Loop-lag probe](#5-loop-lag-probe-raw-hassloopcall_at-issue-1730) |
| How often should active exceptions be reviewed? | Quarterly or before each minor version release. For each exception: is it still necessary, has HA added a better-supported alternative, can it move inside the integration's scope, what is the current risk level? | [§Review Schedule](HA-BOUNDARY-EXCEPTIONS.md#review-schedule) |
| What is the dev-only sim integrations exception? | Two never-shipped test integrations (`ca_dev_thermostat_sim`, `ca_dev_weather_proxy`, Issue #809) were installed into `config/custom_components/` on the user's live HA instance via SSH, at explicit user request, for manual multi-zone testing. | [§2. Dev-Only Test Integrations](HA-BOUNDARY-EXCEPTIONS.md#2-dev-only-test-integrations) |

## Active Exceptions

### 1. Config-Root Data Files

- **Date**: 2026-03-18 (learning DB); widened to the full file set 2026-11-07 (Issue #1401: policy text caught up with files the integration already wrote, no code change)
- **What**: Climate Advisor writes these files to the HA config root (`/config/`), and no others:
  - every per-zone file whose base name is listed in `const.py` `ENTRY_SCOPED_FILES` — today `climate_advisor_state.json`, `climate_advisor_chart_log.json`, `climate_advisor_learning.json`, `climate_advisor_forecast_archive.json`, `climate_advisor_v4_archive.json`, `climate_advisor_v4_backtest.json`, `climate_advisor_v4_model.json`, `climate_advisor_investigation_reports.json`. Each is stored per zone as `<stem>_<entry_id>.json` (`storage_paths.resolve_entry_scoped_path`; a legacy unscoped copy is migrated once) and is deleted when its zone is deleted (`async_remove_entry` → `remove_entry_scoped_files`). The list in `const.py` is authoritative; this bullet is a snapshot. The v4 backtest file is read-only to the integration: `tools/predict_backtest.py --publish` writes it from a dev machine.
  - the pre-0.9.6 shared `climate_advisor_investigation_reports.json` (`INVESTIGATION_REPORTS_FILE`), read once at startup: each zone got its own copy (the entries carry no zone tag) and the shared file is removed (Issue #1415: one zone's save erased the other zones' reports).
  - the short-lived temp files of the atomic writes above (`tempfile.mkstemp()` or `<file>.tmp`, then `os.replace()`).
- **Why**: HA's config directory is the standard persistent storage location for custom integrations that need to store state across restarts (state, learning observations, chart history, forecast and prediction archives, the fitted v4 model).
- **Risk**: Low. Every file is JSON owned entirely by Climate Advisor. None modifies an existing HA file. Deleting one resets that piece gracefully with no impact to HA. A new per-zone file must be added to `ENTRY_SCOPED_FILES` (`tests/test_zone_removal_cleanup.py` enforces it); any other new config-root file needs a new entry here.
- **Resolution plan**: A brief investigation (2026-08-29) found the current persistence already atomic/race-safe (`tempfile.mkstemp()` + `os.replace()`, Issue #493) — there is no known defect driving a migration. Migrating to HA's `Store` API would match HA's recommended pattern but requires a careful one-time data-migration path for existing installs and an equivalent read path for `tools/learning_db.py`/`tools/thermal_health.py` (which currently SSH-read the file directly). Tracked as a future evaluation in [Issue #779](https://github.com/gunkl/ClimateAdvisor/issues/779), not targeted to a specific version.
- **Status**: Active — not urgent; see Issue #779 for the migration tradeoffs

### 2. Dev-Only Test Integrations

- **Date**: 2026-09-01
- **What**: Two never-shipped custom integrations (`ca_dev_thermostat_sim`, `ca_dev_weather_proxy`, built for Issue #809, source at `dev_tools/ha_test_integrations/` in this repo) were copied via SSH into `/config/custom_components/ca_dev_thermostat_sim/` and `/config/custom_components/ca_dev_weather_proxy/` on the live HA instance, outside `custom_components/climate_advisor/`.
- **Why**: The user needed a second, genuinely independent climate + weather entity to manually test multi-zone support (#796/#808) end-to-end, and has only one real thermostat/weather integration configured. Explicitly requested by the user after being flagged as a boundary consideration (AskUserQuestion, confirmed).
- **Risk**: Low-medium. Neither integration is deployed by `tools/deploy.py` (confirmed out of its scope) or touched by any Climate Advisor code. They add two new `climate.*`/`weather.*` entities and their own config entries — reversible by removing the integrations via Settings → Devices & Services and deleting the two folders. No interaction with any existing HA config, entity, or integration.
- **Resolution plan**: Not applicable — these are intentionally temporary dev/test tooling, not a production dependency. Remove both integrations (UI removal + folder deletion) once manual multi-zone testing is complete; no code change required in Climate Advisor itself.
- **Status**: Active — installed for ongoing multi-zone manual testing; safe to remove any time

### 3. AI Task: generate data and the limit lookup (Issue #1336)

- **Date**: 2026-11-20 (owner-approved)
- **What the occupant gets**: the AI Investigator runs on whatever AI provider they already set up in Home Assistant (OpenAI, Google, Anthropic, Ollama, OpenRouter, Nabu Casa Cloud, or a custom integration that offers AI Task). Climate Advisor keeps no key for it. When the AI settings are saved, and before each run, the occupant is warned if the provider's output limit or context window looks too small.
- **What**, and nothing more:
  - **One call:** `ai_task.generate_data`, through the Python helper `homeassistant.components.ai_task.async_generate_data(hass, task_name=..., entity_id=..., instructions=...)`, on the AI Task entity the owner picked in Climate Advisor's AI settings (`ai_task_entity`), or on HA's preferred AI Task entity (Settings > System > AI) when none is picked (`entity_id=None`). No `structure`, no attachments, no `llm_api`. Nothing else in `ai_task`: not `generate_image`, not any other service.
  - **One read-only lookup, for the limit check** (`ai_limits.py`): that entity's entity-registry entry (`config_entry_id`, `config_subentry_id`), then that subentry's options (`hass.config_entries.async_get_entry(id).subentries[sub_id].data`), plus HA's preferred AI Task entity (`gen_data_entity_id` in the `ai_task` preferences) to resolve an empty pick. The keys read are `max_tokens` (Anthropic, OpenAI, Google) and `num_ctx` (Ollama). They are internal to each integration, so a missing or renamed key means "can't check", never an error.
  - Nothing is written to the provider's integration, its config entry, its subentries or HA's AI preferences.
- **Why**: AI Task is Home Assistant's own pattern for "an integration needs an LLM, so let the user bring theirs". It replaced a Climate Advisor-owned key and per-provider code. The limit lookup is the only way to warn before a run: AI Task returns no token counts and no stop reason, and HA's Anthropic and OpenAI integrations raise an error at the output limit instead of returning a partial report.
- **Risk**: Low. One service call on an entity the owner chose, plus a read of settings the owner can already see in the provider's options. The settings keys are not a public HA API, so a provider change can only turn a warning into "can't check".
- **Resolution plan**: None needed while AI Task is HA's recommended path. Re-check the read keys at each HA minor release with the limit-reader unit tests.
- **Built-in Claude** (deprecated in the same issue) called the Anthropic cloud API directly with the owner's key. It was removed in 0.9.101 (Issue #1650), and its line in `claude.md`'s Boundary Rule with it. Climate Advisor no longer calls any AI cloud API itself.
- **Status**: Active. Detail: [AI Integration Brief](ai-integration.md#provider-model-ai-task-first-issue-1336).

### 4. Worker Processes for Long Pure-Python Jobs (Issue #1722)

- **Date**: 2026-11-26 (owner-approved)
- **What the occupant gets**: Home Assistant no longer freezes for a minute or more while Climate Advisor learns. On a Raspberry Pi 4 the old in-process fit froze it for up to 90 s, which could reset a Zigbee stick and raise false "entity not responding" alerts.
- **What**, and nothing more:
  - Climate Advisor starts short-lived Python worker processes of the **same interpreter** (`sys.executable -I -B`: neither `/config` nor `PYTHON*` variables are on the import path, and no `__pycache__` is written into the integration folder). No shell, no other program. The child gets a copy of Home Assistant's environment without secrets: `SUPERVISOR_TOKEN`, `HASSIO_TOKEN` and every name ending in `_TOKEN`, `_KEY`, `_SECRET`, `_PASSWORD`, `_PASSWD` or `_PASS` are removed (`process_offload._child_env`).
  - Only one worker at a time per job kind, under a domain-wide lock: the v4 jobs hold the v4 fit lock, the cycle refit holds the cycle-refit worker lock (so several zones never start several workers).
  - A worker runs only a function named on the `process_offload.JOBS` allowlist, from a hass-free module of Climate Advisor's own package (`v4_shadow`, `night_replay`, `cycle_model`).
  - It talks only through its stdin and stdout pipes (JSON in, JSON out); its log lines come back on stderr and are relayed to Climate Advisor's logger.
  - It writes no files (bytecode caching is off) and makes no network or Home Assistant calls. It sees a stub of `homeassistant.util.dt` only (`now`, `utcnow`, `as_utc`).
  - It runs at nice +10 and is killed and reaped on timeout (`WORKER_TIMEOUT_*` in `const.py`), on unload and on HA stop.
  - If a process cannot be started (`OSError`), the same job runs in an executor thread and one WARNING is logged.
- **Why**: pure-Python CPU work in an executor thread holds the GIL and stalls the event loop, so "offloaded to the executor" is not enough for the v4 fit, the night replay and the cycle-model refit. A separate process has its own GIL. Measured on x86: loop I/O round-trips fell from about 64k/s to about 72/s during a threaded fit, and stayed at idle level with a worker.
- **Risk**: Low. The child runs only code Climate Advisor already ships, on data the coordinator passes it, and cannot reach Home Assistant. The parent applies every result. The risks are an extra interpreter's memory for a few seconds (a fit holds the data in two processes) and a worker that hangs: the timeout kills it, the old model or rates stay, and the next run retries. A platform that cannot start the process falls back to the old thread behaviour.
- **Resolution plan**: None needed while pure-Python fits stay this heavy. Review at each quarterly review: has a job become cheap enough to return to the executor, has HA gained a supported way to run CPU work off the loop, is any new job proposed (each one needs a name on the allowlist and a guard test; see [Process Offload Brief](process-offload-brief.md#adding-a-job)). Free-threaded Python would remove the cause; revisit when HA ships it.
- **Status**: Active. Detail: [Process Offload Brief](process-offload-brief.md).

### 5. Loop-Lag Probe: raw `hass.loop.call_at` (Issue #1730)

- **Date**: 2026-11-27 (phase 4 of the loop-budget plan)
- **What**, and nothing more: `self_measure.SelfMeasure` schedules one self-rescheduling callback with `hass.loop.call_at(when, cb)` every second (one per Home Assistant instance; zones share it by a reference count) and reads `hass.loop.time()` in it. It writes nothing, calls no service and touches no other integration. Unload and HA stop cancel it.
- **Why raw**: the lateness it measures is `loop.time() - scheduled`, on the loop's monotonic clock. `async_call_later` and `async_track_time_interval` hand the callback a wall-clock `datetime`, which a clock change or a frozen test clock moves, and they add their own scheduling layers; both would make the lateness wrong. A failure to start it (a loop without `call_at`/`time()`) is logged at DEBUG and never stops a zone from setting up.
- **Risk**: Low. One tiny callback a second (a few microseconds); it never raises into the loop. Test-side note (Issue #1743): the real-HA scenario driver (`RealHASession._next_due`) does not stop its frozen clock at this timer, or every scenario would step once per simulated second.
- **Resolution plan**: None needed. Revisit if Home Assistant ships its own loop-lag metric.
- **Status**: Active. Detail: `claude.md` (Thread-Safety, self-measurement) and `plans/1726-1727-1730-loop-budget.md` phase 4.

### 6. Turning Off a Fireplace Signal (Issue #1545)

- **Date**: 2026-11-13 (owner rulings on Issue #1545), re-scoped 2026-12-08
- **What the occupant gets**: a fireplace left on is turned off when everyone leaves, and a manual "fireplace on" helper that was forgotten is turned off after 6 hours, with a notice each time.
- **What**, and nothing more: `<domain>.turn_off` with `{"entity_id": <the zone's fireplace signal>}` (`coordinator._fireplace_turn_off`), where the domain is `switch` or `input_boolean` (`fireplace.CONTROLLABLE_DOMAINS`). Sent (1) once when the confirmed occupancy changes to away or vacation while the signal reads on, only if the zone's "turn the fireplace off when everyone leaves" setting is on (default on); (2) once per fire when an `input_boolean` signal has been on for 6 hours. Never `turn_on`, never any other service, never on a `binary_sensor` signal (a status Climate Advisor only reads), and nothing in observe-only (the notice says the fireplace is still on). Sent straight through `hass.services.async_call`, not the thermostat command journal; it is the one off-only entry in `tests/test_service_call_choke_points.py` (`ALLOWED_SITES`), which also checks that the service is the literal `turn_off`. Never sent to an entity Climate Advisor controls or reads for its own decisions (a thermostat, a whole-house fan or its remote or status entity, or a home, vacation or guest toggle, in any zone): the zone settings refuse such a signal, and `_fireplace_turn_off` refuses it again at run time with a warning in the log. In observe-only, a signal shared with another zone is never claimed, so the other zone can still act on it.
- **Why**: the occupant asked for it (the rulings); a signal is a switch the occupant chose for this purpose.
- **Risk**: Low to medium. Turning off a smart plug or relay that powers a gas insert or an electric fireplace stops it; a wood fire keeps burning whatever the switch says, which is why the setting can be switched off and the notice always says what was done. Climate Advisor never starts a fire.
- **Resolution plan**: None needed. Review whether the occupant still wants it at each quarterly review.
- **Status**: Active. Detail: `docs/configuration-options.md` (Fireplace or wood stove) and `docs/08-COMPUTATION-REFERENCE.md` (Fireplace).

### 7. Reading a Schedule Helper (Issues #2004, #2008 and #891)

- **Date**: 2026-12-23 (owner approval)
- **What the occupant gets**: a Home Assistant schedule they picked (comfort periods, awake hours, high-cost hours) can give each day its own times, and Climate Advisor knows next Saturday's times today.
- **What**, and nothing more: `schedule.get_schedule` with `{"entity_id": <a picked schedule helper>}`, asking for its response (`week_schedule.async_read_week`). Only for `schedule.*` entities the user picked in Climate Advisor's settings. No other `schedule` service, nothing is written, and the helper is never changed.
- **Why**: the helper's state only says on or off and when that changes next, which is not enough to plan a week. `get_schedule` is Home Assistant's own public way to read the whole week.
- **Risk**: Low. The call only reads. If it fails, Climate Advisor logs it and uses the zone's normal times.
- **Resolution plan**: None needed. If Home Assistant offers the week as state attributes, read those instead.
- **Status**: Active. `tests/test_service_call_choke_points.py::TestProductionCallSites::test_schedule_site_only_reads` fails if the reader sends anything else.

---

## Resolved Exceptions

_None yet._

---

## Review Schedule

Review all active exceptions quarterly or before each minor version release. For each exception, ask:
1. Is this still necessary?
2. Has HA added a better-supported way to accomplish this?
3. Can this be moved inside the integration's own scope?
4. What is the current risk level?
