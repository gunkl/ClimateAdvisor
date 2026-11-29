<!-- Nav: ← Context: [Architecture Reference](02-ARCHITECTURE-REFERENCE.md) | → Detail: [claude_api.py](../custom_components/climate_advisor/claude_api.py) · [ai_skills.py](../custom_components/climate_advisor/ai_skills.py) · [ai_skills_investigator.py](../custom_components/climate_advisor/ai_skills_investigator.py) · [ai_skills_context.py](../custom_components/climate_advisor/ai_skills_context.py) | ↔ Related: [Learning Engine Design](05-LEARNING-ENGINE-DESIGN.md) · [Computation Reference](08-COMPUTATION-REFERENCE.md) -->

# AI Integration — Architecture Brief (Tier 2)

**Issue #563 (this pass):** the former `"activity_report"` and `"investigator"` skills have
been merged into one `"investigator"` skill with two entry modes — silent/scheduled
narration (no `focus`) and on-demand investigation (`focus` supplied). The old
`ai_skills_activity.py` module is deleted; its genuinely non-redundant context (state
cross-validation, override/fan-ownership details, historical daily summaries) now lives as
context providers in `ai_skills_context.py`, registered in the same `ContextProviderRegistry`
the investigator already used. See [Issue #563](https://github.com/gunkl/ClimateAdvisor/issues/563)
for the full audit of what was ported vs. retired as redundant.

**Issue #1336 (0.9.51):** the AI Investigator can run on any AI provider set up in Home
Assistant, through HA's AI Task. AI settings are install-wide. See
[Provider model](#provider-model-ai-task-first-issue-1336).
**Issue #1650 (0.9.101):** built-in Claude (Climate Advisor's own Anthropic client and key) is
removed. AI Task is the only path; see [Built-in Claude removal](builtin-claude-removed.md).

## Anchors

| Question | Short answer | → Full answer |
|---|---|---|
| Which AI providers can the Investigator use (Issue #1336)? | Any Home Assistant integration that offers an AI Task entity: OpenAI, Google, Anthropic, Ollama, OpenRouter, Nabu Casa Cloud, or a custom one. The occupant picks the entity in AI settings; empty = HA's preferred AI Task entity. Climate Advisor keeps no key. Built-in Claude was removed in 0.9.101. | [Provider model](#provider-model-ai-task-first-issue-1336) |
| What does the AI provider need to be set to (Issue #1336)? | A context window of at least 16k tokens for input (owner decision) and an output limit of at least 8192 tokens with reasoning at medium. A window that holds both (Ollama `num_ctx`) needs 24k; suggest 32768. Token sizes are estimates from character counts. | [Provider requirements](#provider-requirements-issue-1336) |
| Which provider limits can Climate Advisor read and warn about? | Anthropic, OpenAI, Google `max_tokens` (defaults 3000, 3000, 19400) and Ollama `num_ctx` (default 8192). OpenRouter, Nabu Casa Cloud and custom integrations can't be checked. Limits only ever warn; nothing blocks. | [Provider limits](#provider-limits-climate-advisor-can-read) |
| When is the occupant warned about a too-small limit? | Three times, from one reader (`ai_limits.async_read_limits`): after saving AI settings (`ai_limits_warning` step), before each run (`GET ai_limits`, *Run anyway* / *Cancel*), and after a run that hit a limit or came back cut short (error-code and cut-short notices). | [Limit checks](#limit-checks-warn-never-block) |
| Are AI settings per zone? | No, install-wide since 0.9.51. The same values sit on every zone's entry (saving in one zone copies them to all), one shared client serves every zone, and migration v21 unified existing per-zone settings. | [Install-wide settings](#install-wide-settings-and-the-shared-client) |
| What did the move to AI Task give up? | Live streaming (the report appears all at once), cost tracking and the monthly budget, and the "partial report" flag (HA's Anthropic and OpenAI integrations raise an error at the output limit). Accepted by the owner (2026-11-20); built-in Claude, which had all three, was removed in 0.9.101. | [What AI Task does not give](#what-ai-task-does-not-give-accepted-losses) |
| Which reasoning levels does Climate Advisor offer? | None: reasoning is the AI provider's own setting (medium recommended). The `ai_reasoning_effort` option and the built-in client's extended-thinking path were removed in 0.9.101. | [Reasoning: medium at most](#reasoning-medium-at-most) |
| What stops the integration from hammering the AI provider during an outage? | A circuit breaker trips after `AI_CIRCUIT_BREAKER_THRESHOLD` consecutive failures, blocks all calls for `AI_CIRCUIT_BREAKER_COOLDOWN_SECONDS`, then probes once in half-open state before re-closing. It is install-wide since the client is shared. | [Circuit Breaker](#circuit-breaker) |
| How are auto and manual AI requests counted separately, and what resets them? | `auto_requests_today` and `manual_requests_today` are distinct daily counters; `_reset_daily_counters_if_needed()` zeroes both at the top of every `async_request()` call when the date has changed. | [Rate Limiting](#rate-limiting) |
| What is the fixed return shape from every skill execution, regardless of success or fallback? | Every `async_execute()` call returns a 6-key dict: `{success, source, data, error, input_context, raw_response}`. Source is `"ai"`, `"fallback"`, or `"error"`. | [Return Contract](#return-contract) |
| Is there still a separate "activity report" skill? | No (Issue #563) — it was merged into `"investigator"`. The dashboard's silent/scheduled report and the on-demand focus-driven investigation are now two entry modes of the same skill, same prompt, same context-provider registry. | [investigator](#investigator-merged-issue-563) |
| Does the investigator have its own model/token/reasoning config? | No. Those settings were removed with built-in Claude (0.9.101); the provider's own settings apply. The v22 config migration deletes any stored values. | [investigator](#investigator-merged-issue-563) |
| Why did the KNOWN-FIXED ISSUES context section used to grow without bound? | `_fix_is_relevant()`'s escape-hatch rule matched any entry with a non-empty `scope_not_covered` field, which was mandatory on every entry — so all 169 entries always passed regardless of the intended version-scoping. Fixed by removing the field entirely and bounding by recency count instead. | [Known Fixes Context](ai-skills-spec.md#known-fixes-context) |
| What are the full pre/post/invariant contracts for `ClaudeAPIClient.async_request()` and the circuit breaker? | The Tier 3 spec covers the 5-row circuit breaker transition table, the guard sequence for `async_request()`, `ClaudeResponse` mutual-exclusivity invariants, and the AI Task call with its error classification. | [AI client spec](claude-api-spec.md) |
| How do I move an install from built-in Claude to AI Task, and how is it tested on the owner's house? | Add HA's Anthropic integration and an AI Task subentry, untick *Recommended model settings*, set max tokens to 8192 or more and thinking effort to medium, then pick its entity in AI settings. Upgrading to 0.9.101 does not move you (it deletes the stored key and raises a Repairs notice). The owner's live-house checklist is in the migration doc. | [Built-in Claude removal](builtin-claude-removed.md) |
| What are the full contracts for the skill registry, execution pipeline, and the registered skill? | The Tier 3 spec covers `AISkillRegistry` registration and lookup, the 6-step execution pipeline, return contract enforcement, the merged `investigator` skill's context/parse/fallback contracts, and caching behavior. | [AI Skills Framework — Territory Spec](ai-skills-spec.md) |

---

## Provider model: AI Task first (Issue #1336)

**What the occupant experiences.** In AI settings the occupant picks the AI provider they
already set up in Home Assistant, from an entity picker of AI Task entities (OpenAI, Google,
Anthropic, OpenRouter, Ollama, Nabu Casa Cloud, or any custom integration that offers AI
Task). Leaving it empty uses HA's preferred AI Task entity (Settings > System > AI).
Climate Advisor keeps no key, and one setting covers every zone. When they press
*Investigate* they get the same sectioned report, in their Home Assistant language. It
appears all at once instead of writing itself live, and it shows no cost. A household that
keeps their data at home can point it at a local Ollama model.

**One provider path.** `homeassistant.components.ai_task.async_generate_data` on `ai_task_entity`
(`""` = HA's preferred AI Task entity). There is no provider setting. Until 0.9.101 there was a
second one, built-in Claude (Climate Advisor's own Anthropic client and key). Migration v22
removed it, deleted the stored key and raised the `builtin_claude_removed` Repairs notice for
installs that used it ([Built-in Claude removal](builtin-claude-removed.md)).

**Boundary.** Calling `ai_task.generate_data`, and reading the chosen entity's registry entry
and config subentry options for the limit check, is an owner-approved exception
(2026-11-20): [HA Boundary Exceptions §3](HA-BOUNDARY-EXCEPTIONS.md#3-ai-task-generate-data-and-the-limit-lookup-issue-1336).
`manifest.json` adds `"after_dependencies": ["ai_task"]` (load order only; AI Task is not
required for the rest of Climate Advisor). `iot_class` stays `cloud_polling` (the GitHub
issues context still calls the cloud).

**What changes inside Climate Advisor: very little.** Without a `structure`, AI Task returns
plain text, which is what the `## SECTION` parser expects. The system prompt, the
output-language instruction, the parser, the fallback, the circuit breaker, the daily
limits and request history are reused unchanged. Only the transport inside
`ClaudeAPIClient` differs ([AI client spec](claude-api-spec.md#the-call)):

- HA's AI Task always uses its own fixed system prompt and `language=None`, so Climate
  Advisor sends `system_prompt + "\n\n" + user_message` as the task's `instructions`.
- The call runs inside `asyncio.timeout(AI_TASK_TIMEOUT_SECONDS)` (300 s), because `ai_task`
  sets no timeout of its own.
- It returns no token usage, no stop reason and no stream, so there is no cost figure and no
  budget.
- Every `HomeAssistantError` becomes a failure with a stable `error_code` (`ai_output_limit`,
  `ai_context_limit`, `ai_task_no_entity`, `ai_provider_error`) and goes down the existing
  failure path: circuit breaker, then the deterministic fallback.

### Install-wide settings and the shared client

**What the occupant experiences.** AI settings are the same for every zone. The AI settings
step in any zone's options says "applies to all zones", and saving it there sets every zone.
The Investigator is available on every zone's dashboard once AI is on anywhere. The daily
request limits count across all zones together.

- **Same values on every entry.** Climate Advisor still has one config entry per zone and no
  install-level entry. The AI keys (`ai_settings_sync.AI_SHARED_KEYS`: `ai_enabled`,
  `ai_task_entity`, the daily limits, `ai_investigator_enabled`, ...) are kept identical on every entry, so every existing
  per-zone reader keeps working.
- **On save** the AI step writes its own entry through `_commit_section` (which raises the
  usual `reload_needed_<entry_id>` Repairs issue), then
  `ai_settings_sync.async_copy_to_other_entries()` copies the values to every other zone.
  Values take effect on reload, like every other options section (Issue #573); reloading the
  edited zone refreshes the shared client.
- **One shared client** lives in `hass.data[f"{DOMAIN}_ai"]` as
  `{"client": ClaudeAPIClient, "skills": AISkillRegistry}`, install-wide, so not on a config
  entry (each zone's coordinator is its `entry.runtime_data`, Issue #1639). `coordinator.claude_client` and
  `coordinator.ai_skills` point at the shared objects, so callers don't change. It is created
  when `ai_settings_sync.is_ai_configured(entry.data)` (AI on; AI Task can rely on HA's
  preferred entity, so no key or entity is required). Each zone's setup or reload calls
  `client.update_config(...)` with its entry data. The last zone to unload removes it, in
  the same `if not remaining:` block of `async_unload_entry()` that removes the panel.
- **What stays per zone:** each investigation still sends only its own zone's context and
  saves to its own zone's report history (Issue #1415). The circuit breaker, the daily
  counters and `ai_status` are install-wide: every zone shows the same AI status.
- Detail: [Multi-Zone Spec: AI settings](multi-zone-spec.md#ai-settings-are-install-wide-issue-1336).

### Migration v21 (config entry 20 → 21)

**What the occupant experienced on the first start of 0.9.51.** Nothing broke. An install
with a Claude key kept using built-in Claude (removed in 0.9.101, see migration v22 below). If exactly one
zone had AI on (the usual case), its settings now apply to every zone. If several zones had
AI on with different settings, one Repairs notice says which zone's settings were kept.

`__init__.async_migrate_entry`, `version == 20` step, per entry:

1. **Provider.** `ai_provider = ai_settings_sync.provider_of(...)`: an entry with a key stays
   `builtin_claude`; otherwise it gets `ha_ai_task`.
2. **Reasoning.** `ai_reasoning_effort` `"high"` becomes `"medium"`.
3. **Unify.** `pick_install_ai_values([e.data for e in hass.config_entries.async_entries(DOMAIN)])`
   picks the values of the stably-first zone with AI configured (the
   `hass.config_entries.async_entries(DOMAIN)` order that `get_default_coordinator()` and
   `list_zones()` share), from each zone's original values.
   - No zone has AI configured: nothing is unified.
   - Otherwise every entry's data becomes `unified_entry_data(entry.data, values)`.
   - **Backup key.** An entry whose own original AI values differ from the chosen ones keeps
     them under `ai_settings_backup_1336` (`AI_SETTINGS_BACKUP_KEY`), so no key or setting is
     lost. The backup is written once; migration v22 removes the retired keys from it.
   - **Conflict notice.** If another configured zone had different values, the install-wide
     Repairs issue `ai_settings_unified` (`ISSUE_AI_SETTINGS_UNIFIED`, fixed id) is raised
     with placeholder `zone` = the kept zone's title: "AI settings now apply to all zones;
     Climate Advisor kept <zone>'s settings."

Downgrades are unsupported, so the new keys need only a release-notes warning.

### Migration v22 (config entry 21 → 22, Issue #1650)

**What the occupant experiences on the first start of 0.9.101.** If they used built-in
Claude, AI stays on but runs through AI Task with no entity chosen (HA's preferred AI Task
entity; with none set, Investigate shows a "choose an AI Task entity" notice), the Claude key Climate Advisor stored is deleted, and
a Repairs notice ("Built-in Claude was removed") asks them to choose an AI Task entity. If
they did not use built-in Claude, nothing changes. Full detail:
[Built-in Claude removal](builtin-claude-removed.md#what-the-upgrade-does).

`__init__._migrate_ai_settings_v22`, `version == 21` step, per entry:

1. Delete `AI_RETIRED_KEYS` (`ai_provider`, `ai_api_key`, `ai_model`, `ai_reasoning_effort`,
   `ai_max_tokens`, `ai_temperature`, `ai_monthly_budget` and the three `ai_investigator_*`
   model/reasoning/token keys) from the entry, and from its `ai_settings_backup_1336` copy.
2. Entry had built-in Claude selected, AI on and a key: `ai_task_entity` defaults to `""`,
   the persistent Repairs issue `builtin_claude_removed` (`ISSUE_BUILTIN_CLAUDE_REMOVED`) is
   raised and a WARNING is logged. Setup deletes the issue once every zone has AI off or an
   AI Task entity chosen, or HA has a preferred AI Task entity.
3. Entry had built-in Claude selected and AI on but no key: it was not running AI, so
   `ai_enabled` becomes off.

The v21 helpers in `ai_settings_sync.py` (`provider_of`, `pick_install_ai_values`,
`unified_entry_data`, `V21_SHARED_KEYS`) and the retired-key constants in `const.py` stay
only because an entry older than v21 still passes through v21 before v22.

## Provider requirements (Issue #1336)

**What the occupant experiences.** With a provider set to these values, a normal report
comes back whole. Below them the report can be cut off, and on HA's Anthropic and OpenAI
integrations a cut-off reply is an error: the occupant loses the whole AI report and gets a notice
naming the setting to raise (the dashboard), or the non-AI fallback (the non-streaming API).

| Requirement | Value | Constant | Basis |
|---|---|---|---|
| Context window for input | **at least 16k tokens** (16384) | `AI_REQUIRED_CONTEXT_TOKENS` | Owner decision |
| Output limit, reasoning at **medium** | **at least 8192 tokens** | `AI_REQUIRED_OUTPUT_TOKENS` | Recommended; never measured (the built-in client's token logs, the planned source, are gone) |
| Combined window holding both (Ollama `num_ctx`) | **at least 24k** (24576); **suggest 32768** | `AI_REQUIRED_COMBINED_TOKENS` | 16k in + 8k out; 32768 is a convenient power of two, not a measured need |

**Token sizes are estimates.** Every token figure below is the character count divided by 4
**[estimate]**. No real token counts were measured: only the built-in client logged them (at
DEBUG), and no retained log held one before it was removed.

**Why 16k in.** The system prompt is about 13,000 characters (≈3.3k tokens). The five stored
reports on the owner's install carried 19,656–48,074 characters of context (≈4.9k–12k
tokens). Total input is therefore ≈8k–15.3k tokens. 16k covers the largest, with little room
to spare.

**Why 8192 out, at medium.**

1. **The report alone is close to the HA defaults.** Stored reports are 9,405–11,450
   characters (≈2.4k–2.9k tokens). HA's Anthropic and OpenAI integrations default to a
   3000-token output limit, so 3000 is at or just above a normal report *before* any
   thinking.
2. **Thinking counts toward the same limit.** Anthropic: "Thinking tokens count toward the
   `max_tokens` limit", even when the thinking isn't returned.
3. **Climate Advisor already sized medium this way.** The removed built-in client's medium
   thinking budget was 4096 tokens, and its investigator default was 8192 with the
   note "must exceed MEDIUM reasoning budget (4096) + output buffer". ≈2.9k report + 4.1k
   thinking ≈ 7.0k, which fits under 8192 with ≈1.2k to spare. 4096 is not enough at medium.
4. **Adaptive-thinking models give no fixed number.** Anthropic calls effort "a behavioral
   signal, not a strict token budget". 8192 is the fixed-budget arithmetic above, not a
   guarantee; the baseline measures it.
5. **Cost.** Anthropic bills the tokens generated, not the limit, so a higher limit only costs
   more if the model actually writes more. Other providers' billing wasn't checked.

With medium as the highest level, nothing larger than 8192 is recommended.

**Reasoning on the provider.** On AI Task the reasoning level is a provider setting, not a
Climate Advisor one: Anthropic `thinking_effort` = medium on adaptive-thinking models (or a
thinking budget of 4096 or less on fixed-budget models); OpenAI `reasoning_effort` = medium.

### Provider limits Climate Advisor can read

**What the occupant experiences.** For the common providers Climate Advisor can tell, before
a run, that a limit is too small and name the setting to raise. For the others it says it
can't check and runs anyway.

From the HA 2026.10.4 source. These keys are **internal** to each integration, so a missing
or renamed key is treated as "unknown", never as an error.

| Provider (`domain`) | Setting read | Default for AI Task when absent | Compared against | At the default |
|---|---|---|---|---|
| Anthropic (`anthropic`) | subentry option `max_tokens` | **3000**. *Recommended model settings* mode saves the subentry without it | output, 8192 | ⚠️ warn |
| OpenAI (`openai_conversation`) | `max_tokens` | **3000**; raises an error at the limit | output, 8192 | ⚠️ warn |
| Google (`google_generative_ai_conversation`) | `max_tokens` | **19,400** (`RECOMMENDED_AI_TASK_MAX_TOKENS`) | output, 8192 | ✅ OK |
| Ollama (`ollama`) | `num_ctx` (holds input and output; no output cap is set) | **8192** (minimum 2048) | combined, 24576 | ⚠️ warn |
| OpenRouter (`open_router`) | none: the integration has no output-limit option | — | — | unknown, "can't check" |
| Nabu Casa Cloud, custom integrations | integration-specific | — | — | unknown, "can't check" |

No provider stores its model's context window in HA, so the 16k input requirement is
documented only; for Ollama it is part of the combined check.

**How the reader finds them** (`ai_limits.async_read_limits(hass, config)`): resolve the
entity (`ai_task_entity`, or HA's preferred entity from the `ai_task` preferences'
`gen_data_entity_id`, read defensively), find it in the entity registry, take its
`config_entry_id` and `config_subentry_id`, then read
`hass.config_entries.async_get_entry(id).subentries[sub_id].data`. The result shape is the
[`GET ai_limits` response](rest-api.md#get-apiclimate_advisorai_limits-issue-1336).

### Limit checks: warn, never block

**What the occupant experiences.** If a limit looks too small they are told which setting to
raise, in which integration, and can still go ahead. Nothing is ever refused because of a
limit (owner decision).

One reader, called at three moments:

| When | Where | What the occupant sees |
|---|---|---|
| **(a) On save** of the AI settings step | config flow: after `_commit_section` and the copy to other zones, `ai_limits.async_read_limits`; if `ok == false`, a follow-up step `ai_limits_warning` (no fields) | The failed checks (setting, integration, value, required). Saving has already succeeded; submitting the step finishes |
| **(b) Before each run** | dashboard: `GET /api/climate_advisor/ai_limits` before `apiFetchStream('ai_investigate', ...)` | `ok == false`: a warning listing each failed check, with *Run anyway* / *Cancel*. `readable == false`: a one-line note ("can't check this provider's limits; it needs a 16k-token context and an 8k-token output limit") and the run proceeds |
| **(c) After the run** | SSE `error` event `error_code`, or `done` event `cut_short` | `ai_output_limit` / `ai_context_limit`: the setting to raise. `ai_task_no_entity`: "choose an AI Task entity, or set a default under Settings > System > AI". `ai_provider_error`: a generic failure. `cut_short` (`ai_report_cut_short`): the report came back missing required sections; the notice names the setting |

`cut_short` is true when `parse_investigation_response` shows any required section empty
while `full_text` is non-empty. Notices are
16-language strings (frontend `ai` i18n area). Contracts:
[claude-api-spec.md](claude-api-spec.md#error-classification),
[ai-skills-spec.md](ai-skills-spec.md#cut-short-and-error-codes-issue-1336),
[rest-api.md](rest-api.md#ai-investigate-stream-fields-issue-1336).

### What AI Task does not give (accepted losses)

**What the occupant experiences.** The report appears all at once when it is done, there is
no spending figure or monthly cap in Climate Advisor, and a report that runs out of room is
replaced by a notice naming the setting to raise (the non-streaming API returns the non-AI fallback), rather than kept half-written. The owner
accepted all three (2026-11-20).

| Lost on AI Task | Why | What replaces it |
|---|---|---|
| **Live streaming** (status lines, thinking view, sections writing themselves) | `async_generate_data` returns one final result; only the first caller that opens a chat log may attach a delta listener | Status lines still stream; the text arrives as one `text` event |
| **Cost tracking and the monthly budget** | The result carries no token usage (providers write it only to the conversation trace) | Spending limits move to the provider account (for Anthropic, the console usage page). Daily request-count limits stay in Climate Advisor |
| **The partial-report flag** (`truncated`, keep a cut-off report) | No stop reason is returned, and HA's Anthropic and OpenAI integrations raise an error at the output limit, so nothing partial comes back | The requirement, the pre-run warning, `error_code` `ai_output_limit` and the `cut_short` notice |

### Reasoning: medium at most

**What the occupant experiences.** Climate Advisor has no reasoning setting. The reasoning
level is the AI provider's own setting; medium keeps a normal report inside an 8192-token
output limit (see [Provider requirements](#provider-requirements-issue-1336)).

- The `ai_reasoning_effort` option (Low or Medium; a stored High became Medium at migration
  v21) was removed with built-in Claude in 0.9.101. `AI_REASONING_MEDIUM` and
  `AI_REASONING_HIGH` stay defined only so migration v21 can convert, and v22 delete, old
  stored values.
- The built-in client's extended-thinking and adaptive-thinking request shapes are gone.

---

## Scope

**Owns:**
- The AI transport: the AI Task call inside `ClaudeAPIClient` in `claude_api.py` (Issue #1336)
- The provider limit reader (`ai_limits.py`, Issue #1336) and the install-wide AI settings helper (`ai_settings_sync.py`)
- Circuit breaker state machine and rate-limit counters
- Persistence of stats (counters) across HA restarts
- AI skill registry: registration, lookup, and execution pipeline (`AISkillRegistry` in `ai_skills.py`)
- Skill definitions: `AISkillDefinition` blueprints including context builders, response parsers, and fallbacks
- Context assembly for the merged `"investigator"` skill (`ai_skills_investigator.py` orchestrates; individual context providers live in `ai_skills_context.py`)
- Cross-validation logic (HVAC contradiction check, comfort band flag) before each AI call
- The deterministic fallback path when the AI is unavailable or returns an error

**Explicitly does NOT own:**
- Sensor entity for `sensor.climate_advisor_ai_status` — owned by `sensor.py` (entity ids depend on the zone title and install language; look up by unique id — [09-DEBUGGING-GUIDE.md](09-DEBUGGING-GUIDE.md#1-ha-sensor-entities-recommended-first))
- Report history storage (`get_investigation_report_history()`, `store_investigation_report()`) — owned by `coordinator.py`. The AI Activity Report skill/service and its separate `get_ai_report_history()`/`_ai_report_history` storage were retired entirely in Issue #578 (superseded by the deterministic, non-AI Activity Record).
- Thermal model computation — owned by `learning.py`
- Daily record persistence — owned by `coordinator.py` + `learning.py`
- REST API endpoints — owned by `api.py`

---

## Responsibilities

- Call `ai_task.async_generate_data` on `ai_task_entity` (or HA's preferred entity) for every request (Issue #1336)
- Classify every AI Task failure into a stable `error_code` and read provider limits for the three warnings (Issue #1336)
- Enforce a circuit breaker: count consecutive failures, open the breaker on threshold, block calls while open, probe with one request in half-open state
- Enforce daily rate limits independently for auto-triggered and manual-triggered requests
- Enforce a separate investigator rate limit gated also on `CONF_AI_INVESTIGATOR_ENABLED` — this now gates only the on-demand/focus-driven call path (`ClimateAdvisorInvestigateView`), not skill registration itself, so the silent/narration mode stays available to anyone with AI enabled (Issue #563)
- Persist the counters (`get_persistent_stats()` / `restore_persistent_stats()`) so stats survive HA reboots
- Maintain a capped request history deque (no raw content)
- Provide a skill registry: register, overwrite-with-warning, and execute skills by name
- Execute the skill pipeline: context build → AI call → response parse → fallback on failure
- Always return a fixed 6-key dict from `async_execute()`, never raise
- Assemble the merged `"investigator"` skill's context from the `ContextProviderRegistry` (current state, HVAC entity, learning, thermal pipeline, event log + timing correlations + override false-positives + restart history, activity timeline, state cross-validation, override details, daily summaries, AI report history, config, operational design, known-fixed issues, version notes, live GitHub issues); compute pre-call cross-validation flags
- Provide a deterministic fallback that returns the same output schema without calling the AI

---

## Components

| Module | Role |
|---|---|
| `claude_api.py` | `ClaudeAPIClient`: the AI Task transport, circuit breaker, daily rate limits, persistence (the module and class keep their pre-0.9.101 names). One shared instance per install in `hass.data[f"{DOMAIN}_ai"]` (Issue #1336) |
| `ai_limits.py` | `async_read_limits(hass, config)`: reads the chosen provider's output limit / `num_ctx` and returns the `ai_limits` checks (Issue #1336) |
| `ai_settings_sync.py` | Install-wide AI values: `AI_SHARED_KEYS`, `is_ai_configured`, `async_copy_to_other_entries`; plus the v21 migration helpers (`provider_of`, `pick_install_ai_values`, `unified_entry_data`) (Issue #1336) |
| `ai_skills.py` | `AISkillRegistry` + `AISkillDefinition`: skill registration, lookup, execution pipeline, return contract enforcement |
| `ai_skills_investigator.py` | The merged `"investigator"` skill: system prompt, response parser, deterministic fallback, thin context-assembly orchestrator |
| `ai_skills_context.py` | `ContextProviderRegistry` + every individual context provider (15, as of Issue #563) the investigator's context is assembled from, including the render/timeline functions and the state-cross-validation/override-details/daily-summaries providers ported from the retired `ai_skills_activity.py` |

---

## ClaudeAPIClient

The Tier 3 contract is the [AI client spec](claude-api-spec.md). In short:

### Circuit Breaker

The circuit breaker is a three-state machine stored in `_CircuitBreaker`:

| State | Meaning | Transition |
|---|---|---|
| `"closed"` | Normal operation; all calls proceed | → `"open"` after `AI_CIRCUIT_BREAKER_THRESHOLD` consecutive failures |
| `"open"` | All calls blocked; returns `ClaudeResponse(circuit_open=True)` immediately | → `"half_open"` after `AI_CIRCUIT_BREAKER_COOLDOWN_SECONDS` from `opened_at` |
| `"half_open"` | One probe call allowed | → `"closed"` (zeros `consecutive_failures`) on success; → `"open"` on failure |

`_check_circuit_breaker()` is called at the top of `async_request()`, before rate limiting or any call to the provider.

### Rate Limiting

Two independent daily counters track separate request populations:

| Counter | Triggered by | Config cap |
|---|---|---|
| `auto_requests_today` | `triggered_by="auto"` | `CONF_AI_AUTO_REQUESTS_PER_DAY` |
| `manual_requests_today` | `triggered_by="manual"` | `CONF_AI_MANUAL_REQUESTS_PER_DAY` |

A third counter, `_investigator_requests_today`, is checked only by `check_investigator_rate_limit()`, which also verifies `CONF_AI_INVESTIGATOR_ENABLED` before allowing investigator calls.

`_reset_daily_counters_if_needed()` runs at the top of every `async_request()`. It compares today's date to `_RateLimitCounters.counter_date`; if they differ, the daily counters are zeroed and the date is updated.

### No retry, no cost, no budget

There is no retry (a provider that fails at its output limit fails the same way again), no cost estimate and no monthly budget: AI Task returns no token usage, so spending limits are the provider account's. These existed only for built-in Claude (removed in 0.9.101).

### Persistence

`get_persistent_stats()` returns a dict of the counters (`total_requests`, `error_count`, `auto_requests_today`, `manual_requests_today`, `counter_date`, `investigator_requests_today`, `investigator_requests_date`). `restore_persistent_stats()` rehydrates them on coordinator startup (the first zone only, `stats_restored`) and applies the daily reset after a restart past midnight; the `monthly_cost` and `budget_month` keys that older state files hold are ignored.

Request history is a `deque` capped at `AI_REQUEST_HISTORY_CAP`. Each entry records: timestamp, skill name, latency, success, error. No raw prompt content.

---

## AISkillRegistry

### Skill Registration

A skill is described by an `AISkillDefinition` dataclass:

```python
@dataclass
class AISkillDefinition:
    name: str
    description: str
    system_prompt: str
    context_builder: Callable  # async (hass, coordinator, **kwargs) → str
    response_parser: Callable  # (content: str) → dict
    fallback: Callable | None  # (coordinator, context, **kwargs) → dict; None = use _error_result()
    triggered_by: str  # "auto" | "manual" (default "manual")
    parser_takes_language: bool  # the parser is called as parser(raw, language=<code>)
```

`registry.register(skill)` stores the definition under `skill.name`. If a skill with that name already exists, a warning is logged and the entry is overwritten. No type enforcement on callable signatures.

### Execution Pipeline

`async_execute(name, hass, coordinator, claude_client, **kwargs) → dict` runs the following steps in order:

1. Look up `AISkillDefinition` by `name`; return `_error_result("skill not found")` if missing
2. `await skill.context_builder(hass, coordinator, **kwargs)` → `context: str`; on exception, call `skill.fallback(...)` if defined and return, else return `_error_result()`
3. `await claude_client.async_request(skill.system_prompt, context, triggered_by=skill.triggered_by)`
4. On `ClaudeResponse.success=True`: `skill.response_parser(response.content)` → `data` dict; return `{success: True, source: "ai", data: data, ...}`
5. On `ClaudeResponse.success=False`: call `skill.fallback(coordinator, context=context, **kwargs)` if defined → return `{success: False, source: "fallback", ...}`; else return `_error_result()`

### Return Contract

Every `async_execute()` call returns exactly this shape, regardless of path taken:

```python
{
    "success": bool,
    "source": "ai" | "fallback" | "error",
    "data": dict,  # parsed skill output or fallback output
    "error": str | None,  # error message; None on success
    "input_context": str,  # the assembled context string sent to the AI
    "raw_response": str,  # the AI's raw text response; "" on failure
}
```

`async_execute()` never raises; all exceptions are caught and surfaced through `"error"`.

---

## Skills

### investigator (merged, Issue #563)

**Skill name:** `"investigator"` · **triggered_by:** `"manual"` · **No per-skill model overrides** — the
model, maximum tokens and reasoning are the AI provider's own settings.

This is the only skill in the registry. It replaces the former `"activity_report"` and
`"investigator"` skills, which duplicated prompts, config, context assembly, and frontend
streaming code. Two entry modes share one prompt, one context-provider registry, one parser,
one fallback:

- **Silent / scheduled narration** — no `focus` kwarg. Reads as an occupant-facing activity
  readout (what happened, why, anything worth knowing).
- **On-demand investigation** — `focus` kwarg carries the user's described problem. The
  `focus` text is prepended to the assembled context as a user-directed investigation target.

#### Context Sources

Fifteen context providers are registered in `ai_skills_context.py`'s `ContextProviderRegistry`
(`ai_skills_investigator.py:async_build_investigator_context` is a thin orchestrator that calls
`registry.select(focus)` and concatenates the result). Each provider is wrapped in its own
`try/except`; a failure in one does not abort the others — the section is marked unavailable
and assembly continues.

| Provider | Data source |
|---|---|
| `current_state` | `coordinator.data` + fresh HVAC runtime |
| `hvac_entity` | `hass.states.get(climate_entity_id)` |
| `state_cross_validation` | HVAC mode/action contradiction check + comfort-band deadband/swing check (ported from the retired activity context, Issue #563); the swing is the thermostat's learned one-sided hysteresis (Issue #1234), applied by the comfort incident's own rule (mode gate + 0.5 F floor + 2.5 F cap, Issue #1258); the LEARNING - THERMAL MODEL section also states what the swing means, the accepted-cycle count, per-reason reject counts and the coast (Issue #1233) |
| `last_briefing` | Most recent daily briefing text |
| `learning` | Compliance summary, thermal model, weather bias, suggestions, recent daily records |
| `thermal_pipeline` | Per-obs-type rejection/commit counts, `NEVER LEARNED`/`***PIPELINE FAILURE***` markers, engine status |
| `event_log` | Last 200 entries (last N hours, clamped 1–720). Includes: event-type counts, SYSTEM LOG RECORDS, TIMING CORRELATIONS, KNOWN OVERRIDE FALSE POSITIVES, RESTART HISTORY. [See ai-skills-spec.md](ai-skills-spec.md#event-log-provider) for sub-section details. |
| `activity_timeline` | Deterministic markdown event timeline table (ported from the retired activity context; never LLM-authored) |
| `override_details` | Setpoint override count/history/current-override-duration, Issue #321 stuck-grace critical warning, fan ownership transitions plus a fan override count (Issue #578) (ported, Issue #563) |
| `daily_summaries` | Historical multi-day trend summary, only populated when `hours > 36` (ported, Issue #563) |
| `config` | ~11 curated `coordinator.config` fields (comfort/setback temps, schedule, `ai_task_entity`, `learning_enabled`) — not a full config dump |
| `operational_design` | Static prose block explaining fan_status values, deadband behavior, warm-day comfort guard, natural vent mode, contradiction suppression logic |
| `known_fixes` | Fix-history entries from `fix_history.jsonl` (streamed via `fix_history.py`, Issue #702), ranked by relevance to `focus` when given (else recency), bounded to `_KNOWN_FIXES_RECENT_COUNT` (15) plus any not-yet-deployed entry — rendered as the entry's `user_summary` when present, else `title` |
| `version` | Last 5 versions with a `user_summary`, from `fix_history.jsonl` (Issue #702; formerly `RELEASE_NOTES`) |
| `github` | Live open + closed GitHub issues (TTL-cached; trimmed to `number`/`title`/`state`/`labels` before caching, Issue #563), silently omitted on network error |

#### Output Schema

```python
{
    "summary": str,
    "incongruities": str,
    "data_quality": str,
    "errors_warnings": str,
    "hypotheses": str,
    "recommended_actions": str,
    "assumptions": str,
    "full_text": str,  # always holds the complete raw AI response
}
```

`full_text` is always populated; the other keys are section-split from that text. Missing
sections default to `""`. Every section's leading sentence is required (by prompt contract,
Issue #563) to be occupant-outcome language — the human-observable effect before the internal
state that caused it — with `[source: key, value: X]`-style citations demoted to a trailing
parenthetical rather than the subject of the sentence.

#### Fallback

The fallback is deterministic: scans the event log for errors in the last 48 hours, checks
window compliance issues, and counts overrides. Returns the same 8-key dict with
`source="fallback"`. Does not call the AI.

---

## Interfaces

Key public entry points called by external modules:

| Symbol | Module | Caller(s) | Purpose |
|---|---|---|---|
| `ClaudeAPIClient.async_request()` / `async_request_streaming()` | `claude_api.py` | `ai_skills.py` (`async_execute` / `async_execute_streaming`) | Single gate for every AI call |
| `ClaudeAPIClient.update_config()` | `claude_api.py` | `coordinator.py` (each zone's setup or reload, Issue #1336) | Refresh the shared client from the zone's entry data (identical on every entry) |
| `ai_limits.async_read_limits()` | `ai_limits.py` | `api.py` (`GET ai_limits`), `config_flow.py` (`ai_limits_warning` step) | One limit reader for the save-time and pre-run warnings (Issue #1336) |
| `ai_settings_sync.async_copy_to_other_entries()` | `ai_settings_sync.py` | `config_flow.py` (AI settings save) | Copy the saved AI values to every other zone (Issue #1336) |
| `ClaudeAPIClient.get_persistent_stats()` / `restore_persistent_stats()` | `claude_api.py` | `coordinator.py` (startup/shutdown) | Persist the counters across reboots |
| `ClaudeAPIClient.check_investigator_rate_limit()` | `claude_api.py` | `api.py` (`ClimateAdvisorInvestigateView`) | Gate the on-demand/focus-driven call path only — not skill registration (Issue #563) |
| `AISkillRegistry.register()` | `ai_skills.py` | `ai_skills_investigator.py` (module init, via `coordinator.py`) | Register the merged skill definition |
| `AISkillRegistry.async_execute()` / `async_execute_streaming()` | `ai_skills.py` | `api.py` (`ClimateAdvisorInvestigateView`) | Run the skill end-to-end |

---

## Data Structures

```python
@dataclass
class ClaudeResponse:
    success: bool
    content: str  # the AI's raw text; "" on failure
    latency_ms: float
    error: str | None
    rate_limited: bool
    circuit_open: bool
    error_code: str | None  # stable AI_ERROR_* code (Issue #1336)


@dataclass
class _CircuitBreaker:
    state: str  # "closed" | "open" | "half_open"
    consecutive_failures: int
    opened_at: datetime | None  # set when state → "open"


@dataclass
class _RateLimitCounters:
    auto_requests_today: int
    manual_requests_today: int
    counter_date: date  # date of last reset


@dataclass
class AISkillDefinition:
    name: str
    description: str
    system_prompt: str
    context_builder: Callable  # async (hass, coordinator, **kwargs) → str
    response_parser: Callable  # (content: str) → dict
    fallback: Callable | None
    triggered_by: str  # "auto" | "manual"
    parser_takes_language: bool
```

**Persistence:** `get_persistent_stats()` / `restore_persistent_stats()` serialise the `_RateLimitCounters` fields and the totals to/from the coordinator's state JSON. No separate file; written as part of the coordinator's atomic state save.

**Request history:** in-memory `deque` only; not persisted across reboots. Capped at `AI_REQUEST_HISTORY_CAP` entries.

---

## Invariants

1. **Circuit breaker is always checked first.** `async_request()` calls `_check_circuit_breaker()` before rate limiting and before any call to the provider. A `circuit_open=True` response is returned immediately with no side effects on counters.

2. **Daily counters reset at most once per calendar day.** `_reset_daily_counters_if_needed()` runs unconditionally at the top of `async_request()`; the reset is a no-op if `counter_date == today`.

3. **`async_execute()` never raises.** All exceptions in context building, parsing, and fallback invocation are caught and surfaced as `{success: False, source: "error", error: "..."}`.

4. **The return dict from `async_execute()` always has exactly six keys.** All code paths (`"ai"`, `"fallback"`, `"error"`) produce the same key set.

5. **No credential is held.** Climate Advisor stores no AI key: the AI Task entity's own integration holds it. Nothing of the sort is written to request history, logs, API responses or sensor attributes.

6. **Learning suggestion text and evidence ARE sent to the AI.** Corrected during Issue #563 doc convergence — this invariant previously claimed suggestion text was filtered to count+type only, which was true for the retired `activity_report` skill but was never true for `investigator` (the survivor): `build_learning_context()`'s `ACTIVE SUGGESTIONS` section includes each suggestion's full `text` and `evidence` dict. No suggestion-level filtering is currently applied.

7. **The config block is a curated subset.** `build_config_context()` sends about 11 fields and drops the `ai_settings_backup_1336` copy, not the full config.

8. **Request history deque is capped.** Entries beyond `AI_REQUEST_HISTORY_CAP` are evicted from the left; the deque never grows without bound.

9. **Limits only warn.** No limit check refuses a save or a run; `ok == false` only ever produces a warning with *Run anyway* (Issue #1336, owner decision).

10. **AI settings are identical on every zone's entry.** Every write of an `AI_SHARED_KEYS` value goes through the AI step's save (copied to every entry) or migration v21; there is one shared client per install (Issue #1336).

11. **The AI Task path never writes to the provider.** It calls `ai_task.async_generate_data` and reads the chosen entity's registry entry and subentry options; nothing else ([boundary exception §3](HA-BOUNDARY-EXCEPTIONS.md#3-ai-task-generate-data-and-the-limit-lookup-issue-1336)).

---

## Disclosure Path

← Tier 1: [00-PROJECT-INSTRUCTIONS.md](00-PROJECT-INSTRUCTIONS.md)
← Tier 2 parent: [02-ARCHITECTURE-REFERENCE.md](02-ARCHITECTURE-REFERENCE.md)
→ Tier 3: [AI client spec](claude-api-spec.md) · [AI Skills Framework spec](ai-skills-spec.md)
→ Guides: [AI provider migration](ai-provider-migration.md) · [Built-in Claude removal](builtin-claude-removed.md) · [HA Boundary Exceptions §3](HA-BOUNDARY-EXCEPTIONS.md#3-ai-task-generate-data-and-the-limit-lookup-issue-1336)
↔ Siblings: [Learning Engine Design](05-LEARNING-ENGINE-DESIGN.md) · [Computation Reference](08-COMPUTATION-REFERENCE.md) · [State Persistence](state-persistence.md)
