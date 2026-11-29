<!-- Nav: ← Context: [AI Integration Brief](ai-integration.md) | → Detail: [ai_skills.py](../custom_components/climate_advisor/ai_skills.py) · [ai_skills_investigator.py](../custom_components/climate_advisor/ai_skills_investigator.py) · [ai_skills_context.py](../custom_components/climate_advisor/ai_skills_context.py) (source) | ↔ Related: [claude_api.py spec](claude-api-spec.md) (pending) -->

# AI Skill Framework — Territory Spec (Tier 3)

> **Note (0.9.100, Issue #1762):** the classic dashboard (`frontend/index.html`) named in this document was removed (the file is now only a redirect to the dashboard); the dashboard is `new_dashboard.html` + `nd_*.js` (+ `chart_v2.js`). References to `index.html` below describe how the feature was built and tested and are kept as history.

**Issue #563 (this pass):** the former `"activity_report"` skill (`ai_skills_activity.py`) is
retired — deleted entirely. The registry now holds exactly one skill, `"investigator"`, serving
both the silent/scheduled narration use case (formerly `activity_report`, no `focus` kwarg) and
the on-demand investigation use case (`focus` kwarg supplied). Its context is assembled from 16
providers registered in `ai_skills_context.py`'s `ContextProviderRegistry` — including three
ported from the retired activity context (state cross-validation, override/fan-ownership
details, historical daily summaries) and three new deterministic pre-computed sections that
replaced prompt-text rules the model previously had to re-derive (Issue #205 override
false-positive detection, restart-cause-filtered history, and a bounded `KNOWN_FIXES`
cross-check). See [Issue #563](https://github.com/gunkl/ClimateAdvisor/issues/563) for the full
audit.

## Anchors

| Question | Short answer (≤2 sentences) | → Full answer |
|---|---|---|
| What fields must an `AISkillDefinition` provide, and which are optional? | `name`, `description`, `system_prompt`, `context_builder`, and `response_parser` are required. `fallback`, `triggered_by`, `config_key_model`, `config_key_max_tokens`, and `config_key_reasoning` are optional (defaulting to `None`, `"manual"`, and three `None`s). | [AISkillDefinition contract](#aiskilldefinition-contract) |
| What happens when `register()` is called with a name that already exists? | A WARNING is logged and the existing entry is silently overwritten. No exception is raised. | [Registration — duplicate handling](#registration) |
| What does `registry.get()` return for an unknown skill name? | It returns `None`. The caller is responsible for handling the `None` case; `async_execute()` handles it by returning a standard error dict. | [Lookup contract](#lookup-contract) |
| What six keys does `async_execute()` always return, and what does each hold on the error path? | `success=False`, `source="error"`, `data={}`, `error="<message>"`, `input_context=""` (or the assembled context if available), `raw_response=""`. All six keys are always present regardless of which code path is taken. | [Return contract](#return-contract) |
| Is there still a separate `activity_report` skill? | No (Issue #563). It's retired; `ai_skills_activity.py` is deleted. The merged `investigator` skill's silent/no-`focus` call is its functional replacement. | [investigator Skill](#investigator-skill) |
| Why did the KNOWN-FIXED ISSUES context section grow without bound before Issue #563? | `_fix_is_relevant()`'s first rule matched any entry with a non-empty `scope_not_covered` field, which was mandatory on every entry per the release checklist — so all 169 entries always passed regardless of the intended version-scoping. Fixed by removing the field and bounding by recency count (`_select_relevant_fixes()`, 15 most recent + any not-yet-deployed). | [Known Fixes Context](#known-fixes-context) |
| What is the Issue #205 override false-positive pattern, and how is it detected now? | An `override_detected` event within 60 seconds of an automation-initiated event is a known code-path false positive, not a real user override. `_build_known_override_false_positives()` computes this deterministically and hands the model the result — the prompt no longer asks the model to re-derive it from raw timestamps. | [Event Log Provider](#event-log-provider) |
| What sensitive config key does `investigator` strip before including config in context? | `ai_api_key` is removed via `.pop()` on a copy of `coordinator.config` before the config block is serialised into the context string. The config block itself is a curated ~11-field subset, not a full dump. | [Config Provider](#config-provider) |
| What does the `THERMAL OBSERVATION PIPELINE` section in the investigator context show? | Per-type committed/rejected counts with top reason codes, NEVER LEARNED flags when `k_active_cool` or `k_active_heat` is None, pending in-flight observations, and engine status. The system prompt now points at these pre-computed markers directly rather than restating the diagnostic rules as prose (Issue #563). | [§Thermal Observation Pipeline Context](#thermal-observation-pipeline-context) |
| How are times written in the investigator context, and why does each carry a day (Issue #1674)? | Every multi-day section stamps each time `Sat 11-21 10:31` (English weekday, month-day, 24-hour HA-local time; `fmt_day_stamp()` in `ai_skills_context.py`): ACTIVITY TIMELINE rows, ACTIVITY SESSIONS, SYSTEM LOG RECORDS, TIMING CORRELATIONS, KNOWN OVERRIDE FALSE POSITIVES (with seconds), FAN OWNERSHIP HISTORY, the current-override line and the no-AI fallback's notes. A same-day second time drops the day (`Sat 11-21 10:46-11:21`); one past midnight names its own day. The prompt's DAYS AND DATES rule makes the AI keep the weekday and date in every section of its report. | [Day-stamped times](#day-stamped-times-issue-1674) |
| Why do `observation_count_heat`/`_cool` in `LEARNING — THERMAL MODEL` not match `committed` in `THERMAL OBSERVATION PIPELINE`? | They measure different scopes, both by design: `observation_count_heat`/`_cool` are the evidence behind the heat/cool rates (confidence-grading input: the pre-upgrade count, giving way only as newer informative cycles replace or contradict it, plus the cycle model's weighted informative cycles, Issue #1512; not cumulative: it can fall and stays flat in a quiet season); `committed` is a live count of the observations still kept: each kind keeps its own share of `THERMAL_OBS_CAP` (200), none leaves with time (Issue #1523). A large gap is expected on installs with history and is not data loss (Issue #586). | [§Thermal Observation Pipeline Context](#thermal-observation-pipeline-context) |
| Does the registry cache skill responses? | No. The registry has no response cache. Every `async_execute()` call builds a fresh context, calls Claude, and parses a new response. | [Caching](#caching) |
| What invariant holds for `async_execute()` with respect to exceptions? | `async_execute()` never raises to the caller. Every exception inside context building, Claude call, parsing, and fallback invocation is caught and surfaced as a structured error dict. | [Invariants](#invariants) |
| How does a caller know a report was cut off before Claude finished writing it? | Built-in Claude: `ClaudeAPIClient` inspects the Anthropic API's `stop_reason`; `truncated=True` (present only on the AI success path) iff `stop_reason == "max_tokens"` (Issue #420). AI Task returns no stop reason, so since Issue #1336 the investigate view also sets `cut_short` when `parse_investigation_response` shows a required section empty while `full_text` is non-empty, or when `truncated` is true; then `cut_short_code = "ai_report_cut_short"`. | [Cut-short and error codes](#cut-short-and-error-codes-issue-1336) |
| Does the skill pipeline change for AI Task providers (Issue #1336)? | No. `async_execute[_streaming]` still calls `claude_client.async_request[_streaming]`; the client picks the transport by `ai_provider`. Prompt, context providers, parser and fallback are reused unchanged. A failure now carries an `error_code` (`ai_output_limit`, `ai_context_limit`, `ai_task_no_entity`, `ai_provider_error`), and status events carry an i18n `key`. | [Cut-short and error codes](#cut-short-and-error-codes-issue-1336) |
| Where do the skills and client live with several zones? | One shared registry and client per install, `hass.data[f"{DOMAIN}_ai"]` (`{"client", "skills"}`); `coordinator.ai_skills` points at it. Each run still assembles only its own zone's context (Issue #1336). | [AI Integration: install-wide settings](ai-integration.md#install-wide-settings-and-the-shared-client) |

---

## Scope

This spec covers the AI skill framework — the registry, execution pipeline, and the single
built-in skill implementation.

- **File 1:** `custom_components/climate_advisor/ai_skills.py` — `AISkillRegistry`, `AISkillDefinition`, `async_execute()`, `async_execute_streaming()`, `_run_fallback()`, `_error_result()`
- **File 2:** `custom_components/climate_advisor/ai_skills_investigator.py` — the merged `"investigator"` skill: system prompt, response parser, deterministic fallback, thin context-assembly orchestrator, registration
- **File 3:** `custom_components/climate_advisor/ai_skills_context.py` — `ContextProviderRegistry` + all 15 individual context providers, including the render/timeline functions and the providers ported from the retired `ai_skills_activity.py`

**Does NOT cover:**
- The AI transports (AI Task and the deprecated Anthropic one), circuit breaker, rate limiting, cost estimation, error classification — covered by `claude_api.py` ([Claude API Client spec](claude-api-spec.md), [AI Task Transport](claude-api-spec.md#ai-task-transport-issue-1336))
- HA service registration for the `investigator` skill's calls — owned by `coordinator.py`. The separate `ai_activity_report` service and skill entry point were retired entirely in Issue #578 (superseded by the deterministic, non-AI Activity Record).
- Report history storage (`store_investigation_report()`, `get_investigation_report_history()`) — owned by `coordinator.py`

---

## AISkillDefinition Contract

`AISkillDefinition` is a `@dataclass` with these fields:

| Field | Type | Required | Default | Purpose |
|---|---|---|---|---|
| `name` | `str` | Yes | — | Registry key; must be unique (duplicate triggers overwrite-with-warning) |
| `description` | `str` | Yes | — | Human-readable summary; exposed via `list_skills()` |
| `system_prompt` | `str` | Yes | — | Passed verbatim to `claude_client.async_request()` as the system prompt |
| `context_builder` | `Callable` | Yes | — | `async (hass, coordinator, **kwargs) → str`; raises are caught by `async_execute()` |
| `response_parser` | `Callable` | Yes | — | `(raw_response: str) → dict[str, Any]`; raises are caught and cause fallback invocation |
| `fallback` | `Callable \| None` | No | `None` | `(coordinator, **kwargs) → dict[str, Any]`; called when Claude fails or parse fails |
| `triggered_by` | `str` | No | `"manual"` | `"auto"` or `"manual"`; determines which daily rate-limit counter is charged |
| `config_key_model` | `str \| None` | No | `None` | Config key read from `coordinator.config` for per-skill model override |
| `config_key_max_tokens` | `str \| None` | No | `None` | Config key for per-skill max_tokens override (cast to `int` before use) |
| `config_key_reasoning` | `str \| None` | No | `None` | Config key for per-skill reasoning_effort override |

No type enforcement is performed on callable signatures at registration time.

**Note:** The merged `investigator` skill sets all three config-key overrides to `None` — it shares the global `ai_model`, `ai_reasoning_effort`, and `ai_max_tokens` defaults (Issue #563).

---

## AISkillRegistry

### Registration

`registry.register(skill: AISkillDefinition) → None`

**Pre-conditions:** None — the registry accepts any `AISkillDefinition` at any time.

**Behavior:**
- If `skill.name` is not in `_skills`: stores the definition and logs DEBUG.
- If `skill.name` already exists: logs WARNING (`"AI skill '{}' already registered, replacing"`), then overwrites the entry. The old definition is discarded. No exception is raised.

**Post-condition:** `registry._skills[skill.name]` is the just-registered definition.

### Lookup Contract

`registry.get(name: str) → AISkillDefinition | None`

- Returns the `AISkillDefinition` stored under `name`, or `None` if no skill with that name is registered.
- Pure lookup — no side effects.

`registry.list_skills() → list[dict[str, str]]`

- Returns a list of `{"name": str, "description": str}` dicts, one per registered skill, in insertion order.

---

## Execution Pipeline

`registry.async_execute(name, hass, coordinator, claude_client, **kwargs) → dict`

### Pre-conditions

1. `name` is a string (may be any value; unknown names are handled gracefully).
2. `hass` is a live `HomeAssistant` instance — the context builder may call `hass.states.get()`.
3. `coordinator` has a `.config` attribute (dict or `None`) and a `.data` attribute (dict or `None`).
4. `claude_client` is a `ClaudeAPIClient` instance with a callable `async_request()` coroutine method.

### Execution Steps (in order)

1. **Skill lookup:** `self._skills.get(name)`. If `None`, return `_error_result(f"Unknown skill: {name}")` immediately.
2. **Context build:** `await skill.context_builder(hass, coordinator, **kwargs)`. If an exception is raised:
   - If `skill.fallback` is defined → call `_run_fallback(skill, coordinator, **kwargs)` and return.
   - Else → return `_error_result(f"Context builder failed for {name}")`.
3. **Per-skill config override resolution:** Read `coordinator.config` for `config_key_model`, `config_key_max_tokens`, `config_key_reasoning` if those keys are set on the skill definition. `max_tokens` is cast to `int` if the config value is not `None`. Missing config keys produce `None` overrides (which `async_request()` treats as "use global defaults").
4. **Claude call:** `await claude_client.async_request(system_prompt=skill.system_prompt, user_message=context, triggered_by=skill.triggered_by, model=..., max_tokens=..., reasoning_effort=...)`.
5. **Success path:** If `response.success=True`:
   - Call `skill.response_parser(response.content)`. If the parser raises, fall through to step 6.
   - Return `{success: True, source: "ai", data: parsed, error: None, input_context: context, raw_response: response.content, truncated: response.truncated}`.
   - `response.truncated` (and `response.stop_reason`) come from the Anthropic API's `stop_reason` field, which `ClaudeAPIClient` now inspects on every request (both `async_request` and `async_request_streaming`). `truncated=True` iff `stop_reason == "max_tokens"` — the model was cut off before finishing, not because it chose to stop. This is always logged (DEBUG for any stop_reason, WARNING when truncated) so a cut-off report is diagnosable instead of silently indistinguishable from a complete one (Issue #420).
6. **Fallback path:** `response.success=False` or parser raised. Log WARNING. If `skill.fallback` is defined → `_run_fallback(skill, coordinator, context=context, **kwargs)`. Else → `_error_result(response.error or "AI request failed...", input_context=context)`.

### Fallback Trigger Conditions

The fallback is invoked when any of the following occur and `skill.fallback is not None`:

| Trigger | Where in pipeline |
|---|---|
| `context_builder` raises any exception | Step 2 |
| `ClaudeResponse.success=False` (includes rate limit, circuit open, budget exceeded) | Step 6 |
| `response_parser` raises any exception | Step 5 → fall through to step 6 |

If `skill.fallback is None`, all three conditions instead return `_error_result()` with `source="error"`.

### Return Contract

Every `async_execute()` call returns exactly this shape:

```python
{
    "success": bool,  # True only on the AI success path
    "source": str,  # "ai" | "fallback" | "error"
    "data": dict,  # parsed skill output, fallback output, or {} on error
    "error": str | None,  # error message string; None on success
    "input_context": str,  # assembled context string; "" if context build failed early
    "raw_response": str,  # Claude's raw text; "" on failure/fallback
    "truncated": bool,  # True iff Claude's stop_reason was "max_tokens" (AI success path only)
}
```

The first six keys are always present. `truncated` is only present on the AI success path
(step 5) — fallback and error results omit it, and callers should treat a missing key as
`False`. On the AI Task transport `truncated` is never true (no stop reason is returned).
`async_execute()` never raises. The investigate view adds `error_code`, `cut_short` and
`cut_short_code` to what it returns ([below](#cut-short-and-error-codes-issue-1336)).

### Cut-short and error codes (Issue #1336)

**What the occupant experiences.** When a run fails at the provider, the dashboard shows the
non-AI fallback report and a notice in their language that says why: the output limit, the
context window, no AI Task entity chosen, or a general provider failure. When a report comes
back with sections missing, it is shown with a "cut short" notice naming the setting to
raise. Status lines are shown in the viewer's language.

These fields are added by `api.py` `ai_investigate` (SSE and non-streaming JSON alike); the
existing protocol is otherwise unchanged.

| Field | On | Value | Rule |
|---|---|---|---|
| `key` (+ `params` if any) | every `{"type": "status", "text": ...}` event | `ai.status_gathering`, `ai.status_sending` or `ai.status_provider` | The dashboard renders `key` from `frontend/i18n/ai/<lang>.json` and falls back to `text` |
| `error_code` | `{"type": "error", "message": ...}` events, and the non-streaming result | `ai_output_limit` / `ai_context_limit` / `ai_task_no_entity` / `ai_provider_error`, or `null` | From the client's classification ([Error classification](claude-api-spec.md#error-classification)); `null` for failures that are not provider errors (rate limit, circuit open, ...) |
| `cut_short` | the `done` event, and the non-streaming result | bool | `true` iff `parse_investigation_response(full_text)` has any required section empty while `full_text` is non-empty, **or** `truncated` is true |
| `cut_short_code` | same, only when `cut_short` | `"ai_report_cut_short"` (`AI_CUT_SHORT`) | Frontend i18n key for the notice |

Required sections are the seven `## HEADER` sections in the [Response Parser](#response-parser)
table. The check reuses that parser; there is no second parser. A reply that is empty
altogether is not `cut_short` by this rule (`full_text` is empty).

**Pipeline effect:** none. A failure with an `error_code` is still `response.success=False`,
so step 6 runs the fallback exactly as before; the code only changes what the occupant is
told.

### `_run_fallback()` contract

`_run_fallback(skill, coordinator, context="", **kwargs) → dict`

- Calls `skill.fallback(coordinator, **kwargs)`. Note: `context` is NOT passed to the fallback callable; it is stored in the return dict's `input_context` field only.
- On success: `{success: True, source: "fallback", data: <fallback_result>, error: None, input_context: context, raw_response: ""}`.
- If the fallback itself raises: logs EXCEPTION, returns `_error_result(f"Both AI and fallback failed for {skill.name}", input_context=context)`.

---

## Caching

The registry has no response cache. No memoisation, no TTL, no invalidation path. Every `async_execute()` call:
- Awaits a fresh `context_builder` call
- Makes a live Claude API request (subject to the `ClaudeAPIClient` circuit breaker and rate limits)
- Parses a new response

Response persistence (history storage, timestamps) is the responsibility of `coordinator.py`, not the registry.

---

## `investigator` Skill

**Registered name:** `"investigator"` · **triggered_by:** `"manual"` · **No per-skill config overrides** (Issue #563 — shares the global `ai_model`/`ai_reasoning_effort`/`ai_max_tokens` config; `CONF_AI_INVESTIGATOR_MODEL`/`_MAX_TOKENS`/`_REASONING` constants remain defined only so the historical v13→v14 config migration doesn't break old installs — nothing reads them)

This is the sole skill in the registry — the former `activity_report` skill is retired. Two
entry modes share this one definition:
- **Silent / scheduled narration** — no `focus` kwarg (functional replacement for the retired
  `activity_report`)
- **On-demand investigation** — `focus` kwarg carries the user's described problem

### Context Builder

`async_build_investigator_context(hass, coordinator, **kwargs) → str`

A thin orchestrator: calls `ContextProviderRegistry.select(focus, narration=...)`
(`ai_skills_context.py`), sorted by `priority` and filtered either by a `focus` keyword or,
for the narration path, by a flat `priority <= 1` cutoff, then concatenates each provider's
output. Each provider is wrapped in its own `try/except`. If a provider fails, its section is
replaced with `"  unavailable"` and assembly continues — a failure in one provider never
aborts the others. As of Issue #925 there are 16 registered providers; treat the
registration list in `ai_skills_context.py` (search `_PROVIDER_REGISTRY.register`) as
authoritative if this table and the code ever disagree.

**Narration vs investigation scope (Issue #563, revised Issue #920):** the skill's
`narration=True` kwarg caps providers to `priority <= 1` (current-state and
recent-activity data only). Its only callers — `ClimateAdvisorAIActivityView` and the
`ai_activity_report` service — were retired in Issue #578 along with the AI Activity
Report feature, so no live code path currently sets `narration=True`; the `priority`
gating remains in `ai_skills_investigator.py` in case a future skill entry point needs
it.

As of Issue #920, the on-demand `ai_investigate` (SSE) path applies the **same**
`priority <= 1` narrowing by default (an empty `focus`, or a `focus` with no recognized
keyword, no longer means "audit everything") — this cuts the technical-jargon volume of
a default investigation. Callers opt into the old "all 15 providers" behavior by passing
`deep=True` (surfaced in the dashboard as the "Deep investigation" checkbox). The
`config` provider was reclassified from priority 2 to priority 1 as part of this change,
since `comfort_heat`/`comfort_cool` — the values the system prompt's NUMERIC
VERIFICATION RULE checks against — are supplied only by that provider; it must remain
available by default. The `Narration`/`Default (non-deep)` column below reflects the
`priority` cutoff shared by both paths, not a separately maintained list.

| Provider name | Priority | Narration / Default (non-deep) | Section label | Data source |
|---|---|---|---|---|
| `current_state` | 0 | ✅ | `CURRENT STATE` | `coordinator.data` + fresh HVAC runtime; since Issue #1696 also `indoor_dew_point` / `outdoor_dew_point` (with RH), `humid_air_guard` and `humid_decisions_today` (`coordinator.humidity_display()` / `humid_decisions_today()`) |
| `hvac_entity` | 0 | ✅ | `HVAC ENTITY` | `hass.states.get(climate_entity_id)` — `hvac_mode` and `current_temperature`; plus, when a remote (bedroom) sensor is configured (Issue #1194 d), a `remote_sensor_offset:` block from `AutomationEngine.remote_offset_state()`: `state` (`active`/`holding`/`frozen`/`gated`/`stale`/`clamped`/`inactive`), `detail`, `comfort_target`, `commanded`, `offset_applied` (signed, display unit) and `offset_applied_f`, `clamp_limit`, `gate_reason`, `last_decision_reason`, `remote_reading`, `remote_reading_age_s`, `text`. The same view is the `remote_offset` key of the diagnostic snapshot |
| `state_cross_validation` | 0 | ✅ | `STATE CROSS-VALIDATION` | HVAC mode/action contradiction check + comfort-band deadband/swing check — ported from the retired activity context (Issue #563); the swing compared against is the thermostat's learned one-sided hysteresis (how far below the heat setpoint / above the cool setpoint it lets the room drift before starting the equipment, Issue #1234; default 1.5°F until learned); **since Issue #1258 it is the comfort incident's own rule** (`swing.within_thermostat_hysteresis` + `COMFORT_DEVIATION_FLOOR_F`): the swing counts only while `hvac_mode` holds that direction (heat/heat_cool/auto below the floor, cool/heat_cool/auto above the ceiling), the tolerance is the learned swing (1.5°F default) floored at 0.5°F and capped at 2.5°F (`learned (capped)` in the line when the cap bit), otherwise only 0.5°F, so a cold room with the thermostat Off is `[FLAG]`, and a room inside the swing in heat is `[OK] ... within tolerance` with the tolerance, its source (learned/default) and the mode in the line; **unit-aware since Issue #1050**: the thermostat's `current_temperature` is read through `read_attribute_temp_f()` (internal °F, no hand-applied x5/9), all comparisons run in °F, and the `[FLAG]`/`[OK]` text, margins and deadbands are rendered in the user's unit with `format_temp` / `format_temp_delta` (a Celsius home no longer sees "Indoor 19.0F < comfort_heat 71.6F -- below by 52.6F") |
| `last_briefing` | 1 | ✅ | `LAST BRIEFING` | `coordinator._last_briefing` — the most recently rendered daily briefing text, verbatim |
| `learning` | 1 | ✅ | `LEARNING — *` (5 sub-sections) | Compliance summary, thermal model, weather bias, active suggestions (full text + evidence, unfiltered), last N daily records |
| `thermal_pipeline` | 1 | ✅ | `THERMAL OBSERVATION PIPELINE` | Per-type committed/rejected counts, top reason codes, pending observations, `NEVER LEARNED` / `*** PIPELINE FAILURE ***` markers |
| `event_log` | 1 | ✅ | `EVENT LOG` + `SYSTEM LOG RECORDS` + `TIMING CORRELATIONS` + `KNOWN OVERRIDE FALSE POSITIVES` + `RESTART HISTORY` | `coordinator._event_log` filtered to last N hours via `filter_events_by_window()` (`kwargs.get("hours", 168)`, clamped 1–168 as of Issue #920 — matches the real `EVENT_LOG_MAX_AGE_HOURS` retention ceiling; the old 1–720 clamp was dead since retention never held more than 168h), then budget-limited to 200 entries + `log_capture` ring buffer; see [Event Log Provider](#event-log-provider) |
| `activity_timeline` | 1 | ✅ | `ACTIVITY TIMELINE` | Deterministic markdown event timeline table — ported from the retired activity context (Issue #563); never LLM-authored. Also clamped to 1–168h (Issue #920, was 1–720) |
| `activity_sessions` | 1 | ✅ | `ACTIVITY SESSIONS (for Activity Summary only)` | Deterministic gap-bounded session grouping (Issue #925) — the LLM's sole input for the `## ACTIVITY SUMMARY` output section; deliberately separate from `ACTIVITY TIMELINE` above (which stays raw/technical for the rest of the report). See [Activity Sessions Provider](#activity-sessions-provider) |
| `override_details` | 1 | ✅ | `MANUAL OVERRIDES TODAY` + `FAN OWNERSHIP HISTORY` | Override count/history/current-duration, Issue #321 stuck-grace critical warning, fan ownership transitions — ported (Issue #563) |
| `config` | 1 (was 2, Issue #920) | ✅ | `CONFIGURATION` | See [Config Provider](#config-provider) |
| `daily_summaries` | 2 | ❌ (opt in via `deep=True`) | `HISTORICAL DAILY SUMMARIES` | Only populated when `hours > 36` — ported (Issue #563) |
| `operational_design` | 3 | ❌ (opt in via `deep=True`) | `CA OPERATIONAL DESIGN` | Static prose block (fan_status values, deadband, warm-day guard, natural vent, contradiction logic) |
| `known_fixes` | 3 | ❌ (opt in via `deep=True`) | `KNOWN-FIXED ISSUES` | See [Known Fixes Context](#known-fixes-context) — the system prompt's KNOWN-FIXED ISSUES cross-check (rule #8) is effectively dormant on a default (non-deep) run |
| `version` | 3 | ❌ (opt in via `deep=True`) | `RUNNING VERSION` + `RECENT RELEASE NOTES` | Last 5 versions with a `user_summary`, streamed from `fix_history.jsonl` via `fix_history.py` (Issue #702; formerly `RELEASE_NOTES` in `const.py`) |
| `github` | 4 | ❌ (opt in via `deep=True`) | `GITHUB REPOSITORY` + `RECENT GITHUB ISSUES` | Live open + closed GitHub issues (TTL-cached; trimmed to `number`/`title`/`state`/`labels` before caching — Issue #563); silently omitted on network error |

**Optional focus:** `kwargs.get("focus", "")` is prepended as `=== INVESTIGATION FOCUS (USER-DIRECTED) ===` if non-empty. Never combined with `narration=True` in practice. A recognized focus keyword still selects its tag-matched provider subset regardless of `deep`; an unrecognized keyword falls back to the same `priority <= 1` default as an empty focus (Issue #920 — previously fell back to "everything").

### Thermal Observation Pipeline Context

`build_thermal_pipeline_context(hass, coordinator, **kwargs) → str` (`ai_skills_context.py`)

Builds the `=== THERMAL OBSERVATION PIPELINE ===` section. Purpose: let the AI distinguish `k_active_cool=None because never tried` from `k_active_cool=None because every attempt failed` vs. `k_active_cool=None because pipeline bug silently discarded all observations`.

**Per-type rows:** For each obs_type (`hvac_heat`, `hvac_cool`, `passive_decay`, `fan_only_decay`, `ventilated_decay`, `solar_gain`), the section shows:
- Committed count / total attempts (committed + rejected)
- Top rejection reason code and occurrence count (or `"no rejections"`)
- `NEVER LEARNED — k_active_cool is None` flag when obs_type is `hvac_cool` and `k_active_cool` is `None`
- `NEVER LEARNED — k_active_heat is None` flag when obs_type is `hvac_heat` and `k_active_heat` is `None`
- `*** PIPELINE FAILURE INDICATOR ***` when 0 committed HVAC observations exist despite non-zero rejections

**Committed/rejected scope (Issue #586):** `committed` here is a live count of the `thermal_observations` still kept (Issue #1523: each kind keeps its own share of `THERMAL_OBS_CAP` (200), `THERMAL_OBS_KIND_CAPS`, its own oldest leaving first; none leaves with time and no kind pushes another out); `rejected` is a live count of `_rejection_log[obs_type]`, capped at 100 per type (FIFO-evicted, rendered as `"100+ (capped)"` once at the cap). Both are intentionally different in scope from `observation_count_heat`/`observation_count_cool` in the `LEARNING — THERMAL MODEL` section, which are the evidence that drives confidence grading (since Issue #1512 the pre-upgrade count, which gives way only to newer informative cycles, plus the cycle model's informative cycles). A large gap between the two (e.g. cumulative 24 vs. windowed 0 committed) is expected on installs with enough history and does not indicate lost data — the section now carries an explicit NOTE to this effect rather than leaving the two numbers unexplained.

**Pending observations:** in-flight observations from `coordinator._pending_observations` (type, elapsed minutes, sample count). Heating and cooling have only an active phase: since Issues #1512/#1516 their rates come from the pooled cycle model (each closed cycle judged at once, refits throttled), not from a per-observation commit, and there is no `post_heat` phase.

**Rejection codes (Issues #1512/#1516):** the per-type summary splits rejections into operational interruptions (`abandoned`, `indoor_unavailable`, `new_session_started`, `fan_activated`, `hvac_mode_switch`) and quality failures (`too_few_samples`, `too_few_blocks`, `small_delta`, `ols_*`, `window_too_short`, `no_interior_peak`, the cycle model's `cycle_too_short`, `cycle_signal_below_resolution`, `cycle_excluded_window_fan`, `cycle_setpoint_change`, `cycle_gap_restart`, `cycle_thermostat_unavailable`, `cycle_no_off_edge`, `cycle_sensor_swap`, and the historical `hvac_run_too_short`, `hvac_signal_below_resolution`, `no_k_passive` still in stored history). The investigator and the Analysis/Debug panes show them in plain words. The AI is told, in plain words, that heat/cool rates come from the cycle model (it learns from every informative cycle, is honest about short whole-degree cycles by grading them `low` and never `high`, and old cycles give way only to newer cycles, never with time), that on v4 zones decisions use v4's rate and the cycle model's measurement is shown beside it (one `cycle model: ...` line per mode when the decision rows carry it, rates in the display unit per hour and the coast in the display unit), and that the open-window rate never stands in for the closed-house rate.

**Engine status:** `get_engine_status()` output is appended via `format_engine_status_for_ai()`.

**System prompt no longer restates these rules (Issue #563).** The `THERMAL PIPELINE HEALTH rules:` prose block that used to ask the model to re-derive pipeline health from raw counts has been deleted; the prompt now instructs the model to trust the `***`/`NEVER LEARNED`/`NOTE:` markers this provider already computes, rather than re-deriving them.

### Event Log Provider

`build_event_log_context(hass, coordinator, **kwargs) → str` (`ai_skills_context.py`)

Assembles five sub-sections:

1. **`EVENT LOG`** (from `coordinator._event_log`) — event-type counts only, last N hours. Prior to Issue #578 this section also tried to extract "error"/"warning" entries by checking whether a CA event's `type` string happened to contain those substrings (coincidental naming, not severity — CA event-log entries have no severity field) — that check is now `SYSTEM LOG RECORDS` below.

**Filter-then-limit order (Issue #432):** This sub-section, `build_event_timeline_table` (the Activity dashboard's timeline table — see [Activity Timeline Spec](activity-report-table.md)), and `build_override_details_context`'s fan-ownership scan all call the shared `filter_events_by_window(event_log, hours, now, *, limit=None)` helper (`ai_skills_context.py`) as the single source of truth for this filtering, replacing three previously-independent inline `event_log[-200:]` slices. The helper filters by the requested time window **first**, then applies the 200-entry render/context budget — the reverse of the old order, which could slice away in-window events before the time filter ever ran on a non-chronological log. It returns `(filtered_entries, limited)`: `limited=True` means the 200-entry budget trimmed an otherwise-larger in-window result. This is a distinct condition from the stored log simply not reaching back far enough to cover the requested window in the first place — that condition is surfaced at the API layer as `is_truncated`/`oldest_available` (see [REST API Brief](rest-api.md)), not by this provider.

**`TIMING CORRELATIONS` and `KNOWN OVERRIDE FALSE POSITIVES` now apply their own `filter_events_by_window` call (Issue #840).** `_build_timing_correlations(events, hours, now)` and `_build_known_override_false_positives(events, hours, now)` both take the raw `coordinator._event_log` and internally call `filter_events_by_window(events, hours, now)` (time window only, no `limit=` — unlike the 200-entry-capped call in the `EVENT LOG` sub-section above) before scanning. Before Issue #432 and through Issue #840, both functions received the raw, unfiltered `coordinator._event_log` with no time window and no size cap at all; that gap is what #840 closed. Issue #840 also replaced each function's nested O(events²) scan with a sort-once + `bisect` lookup per event. `EVENT_LOG_CAP` is 4000 (up from 500), so both changes matter for a long-lived log: the previous unbounded scan over 4000 events was both slower and could surface correlations far outside the requested window (Issue #864 tracks adding debug-level count/duration logging for future monitoring of these two providers).
1b. **`SYSTEM LOG RECORDS`** (Issue #578, `log_capture.py`) — real WARNING+/ERROR Python `LogRecord`s captured by a `logging.Handler` attached to the `custom_components.climate_advisor` logger namespace at integration setup (see `log_capture.install()` in `__init__.py`), filtered to the last N hours. Captures every existing `_LOGGER.warning()`/`.error()` call site in the package automatically.
2. **`TIMING CORRELATIONS`** — manual events whose delay from a prior automation event matches a known automation cycle period (30/90/5/10 min ± 2 min tolerance) — suggests the "manual" event may actually be automation-caused.
3. **`KNOWN OVERRIDE FALSE POSITIVES`** (Issue #563) — `override_detected` events within 60 seconds of an automation-initiated event (e.g., `nat_vent_*`, `classification_applied`, `grace_started`). Distinct from Timing Correlations above — a deterministic ≤60s match, not a cycle-period match.
4. **`RESTART HISTORY`** (Issue #563) — `_build_restart_summary()` breaks down `system_restarted` events by `cause` (already computed by `coordinator.py`'s restart classification, Issue #403/#413/#1110: `user_restart`/`version_changed`/`reload`/`unknown`). `reload` (Issue #1110) is a Climate Advisor zone reload — the clean shutdown was written by the config-entry unload path (`_persist_shutdown_diagnostics(kind="unload")`, persisted as `LearningState.last_shutdown_kind`), not by the `EVENT_HOMEASSISTANT_STOP` listener (`kind="ha_stop"` → `user_restart`); state persisted before #1110 has no kind and falls back to `hass.is_running`. Only `cause=unknown` restarts are presented as noteworthy; benign restarts are never narrated as problems — this closes the "6 restarts today" hallucination class, which previously happened because only a raw count was visible with no cause breakdown.

### Day-stamped times (Issue #1674)

**Occupant problem:** a 7-day report listed "1:34 AM", "6:15 AM", "10:46 AM to 11:21 AM" with
no day, so events from different days blurred together; the AI copied the bare `HH:MM` the
context gave it. Original design gap (the sections were built for a 24-hour window), not a
regression.

**One compact style everywhere** (token budget): `Sat 11-21 10:31` — English weekday, `MM-DD`,
24-hour clock, in Home Assistant local time (a naive stored time is read as UTC, like
`_parse_event_time()`). English names on purpose (not the locale-dependent `%a`). Helpers in
`ai_skills_context.py`:

| Helper | Output | Used by |
|---|---|---|
| `fmt_day_stamp(dt, seconds=False)` | `Sat 11-21 10:31` / `Sat 11-21 21:54:36` | `_fmt_time()` (every timeline row, SYSTEM LOG RECORDS, FAN OWNERSHIP HISTORY), TIMING CORRELATIONS, KNOWN OVERRIDE FALSE POSITIVES, `Current override: active since ...`, the entity outage `since ...` and fan-off `started ...` facts, the fallback's rapid nat-vent cycling note |
| `fmt_clock_near(dt, ref)` | `11:21` on `ref`'s day, else the full stamp | a second time printed right after a stamp (the prior automation event in TIMING CORRELATIONS, the matched event in KNOWN OVERRIDE FALSE POSITIVES, a collapsed run's end) |
| `fmt_day_span(start, end)` | `Sat 11-21 10:46-11:21`, `Sat 11-21 06:15` (one moment), `Fri 11-20 23:50-Sat 11-21 00:10` | ACTIVITY SESSIONS headers, the no-AI fallback's Activity Summary |

A collapsed timeline run prints its range after the row's own stamp as bare clocks
(`Sensor all closed x5 (16:48-17:36)`), naming the end's day only when the run crosses
midnight (`(23:50-Sat 11-21 00:10)`). MANUAL OVERRIDES TODAY keeps bare `HH:MM` (one day by
definition). Log lines that mention a near-future clock time (`ends 14:30`) are unchanged: the
SYSTEM LOG RECORDS stamp already names the day.

**Prompt:** `_SYSTEM_PROMPT`'s DAYS AND DATES rule tells the AI to keep the weekday and date
with every time it mentions in any section; the ACTIVITY SUMMARY format is
`<weekday> <month-day> <start> to <end>: <sentence>`, and its calibration example is dated. The
drift guardrail counts a line that does not open with a weekday, a date and a time.

**Dashboard:** `build_event_timeline_wire()` rows also carry `ts` (the row's first event, ISO
with offset); the Activity record shows `ND.fmtDateTime(ts)` in the viewer's language and
falls back to the English `time` stamp. Tests: `tests/test_report_dates_1674.py`.

### Activity Sessions Provider

`build_activity_sessions_context(hass, coordinator, **kwargs) → str` (`ai_skills_context.py`)

Builds the `=== ACTIVITY SESSIONS (for Activity Summary only) ===` section (Issue #925)
— the only context the model may draw on when writing the `## ACTIVITY SUMMARY` output
section (see [Response Parser](#response-parser) below).

**Session grouping (`_group_timeline_sessions()`):** shares `_render_timeline_events()`
with `build_event_timeline_table()` (one per-event render pass, no duplicated
`EVENT_RENDERERS` dispatch), but applies a different grouping strategy: a new session
starts whenever the gap since the previous event exceeds `_SESSION_GAP_MINUTES` (25
minutes) of quiet, across ANY event type — unlike the timeline table's
consecutive-*same-type*-only collapsing. This is what absorbs a tightly-clustered burst
of different event types (e.g. a comfort-band change, a fan cycle, and a
reclassification within one minute) into a single unit instead of N separate lines.

**What each session carries:** start/end time (and `time_range`, the day-stamped
`fmt_day_span()` header text, Issue #1674), indoor/outdoor temp at session start and
end, and `event_lines` — each event's already-fairly-plain `ev_text` (e.g.
"Classification applied: warm (warming)"), deliberately **excluding** `settings_text`
(the most jargon-dense field, e.g. `"setpoint: 72°F Cool (64°F Heat)"`, `"mode:
heat→cool"`) so the model has less technical material to draw from when writing its one
sentence per session.

**Plain-fact whitelist (Issue #925 follow-up):** blanket-excluding `settings_text` also
threw out a small number of genuinely useful, non-jargon facts — most notably an
RF-remote-armed fan timer's duration (`"remote timer: 4h"`), which lives only in
`settings_text`. `_extract_plain_facts()` recognizes a narrow whitelist of safe patterns
(currently: remote timer duration, remote speed setting) via regex and appends them as a
plain-English parenthetical onto the corresponding `event_lines` entry (e.g. "Fan
override applied (4-hour timer)") — never a general `settings_text` passthrough, so it
cannot reintroduce `setpoint:`/`mode:` jargon.

**Why a separate section from `ACTIVITY TIMELINE`:** the raw timeline table (and its
`settings_text` column) remains available to the model for the rest of the report's
investigative sections — system prompt rule #11 (tracing automation actions to cause)
still needs it. `ACTIVITY SESSIONS` exists solely to give `## ACTIVITY SUMMARY` a
bounded, lower-jargon input distinct from that raw table.

### Known Fixes Context

`build_known_fixes_context(hass, coordinator, **kwargs) → str` (`ai_skills_context.py`)

**Migration rationale:** Prior releases stored `RELEASE_NOTES`/`KNOWN_FIXES` in `const.py`, which made up 91% of the file and was imported on every installation regardless of whether AI was enabled (Issue #702). The data now lives in `fix_history.jsonl` and is streamed on-demand via `fix_history.py`.

**Ranking and relevance:** `build_known_fixes_context()` calls `async_search_fix_history()`, which ranks by relevance to the investigation's `focus` keyword (when given) rather than recency alone. Always-included entries: not-yet-deployed fixes (`version_fixed > current`) + the 15 most recent by count. A matching fix from three releases ago outranks an unrelated fix from last release (the old recency-only window couldn't do this).

**Rendering fallback:** Each entry renders its `user_summary` field when present, falling back to `title` — internal refactors with no occupant-facing outcome omit the summary.

**Unit-aware context text (Issue #1050, Part of #1048).** Every temperature the providers print follows the zone's `temp_unit` and is built from internal °F through the shared helpers, never an `F` literal: `config` (comfort band, setbacks via `display_temp`, symbol from `UNIT_SYMBOL`), `current_state` / daily-record lines, `state_cross_validation` (above), `override_details` (`#n  t  old -> new  (+mag, direction)` via `format_temp` / `format_temp_delta`; the stored `old_temp` / `new_temp` / `magnitude` are internal °F) and the investigator's repeated-setpoint-rejection note (`display_temp` + `UNIT_SYMBOL`). New activity-log renderers receive `unit` as their second argument and must do the same -- see [temperature-conversion.md](temperature-conversion.md#display-sites-and-reason-strings-issue-1050-part-of-1048). Event payload fields named `*_f` stay °F.

### Config Provider

`build_config_context(hass, coordinator, **kwargs) → str` (`ai_skills_context.py`)

Assembled from `dict(coordinator.config or {})`. Before serialisation, `cfg.pop("ai_api_key", None)` is called. **This is a curated ~11-field subset** (`comfort_heat`, `comfort_cool`, `setback_heat`, `setback_cool`, `wake_time`, `sleep_time`, `briefing_time`, `ai_enabled`, `ai_model`, `learning_enabled`), not a full config dump — an earlier draft of this doc/investigation incorrectly described it as a full dump; verified against source during the Issue #563 pass.

### Daily Records Access Pattern

The `learning` provider's daily records sub-section uses direct internal access:
```python
state_obj = getattr(learning, "_state", None)
records = getattr(state_obj, "records", None)
```
This bypasses the public `LearningEngine` API. The last 14 records are rendered with computed `window_rec` values (`"opened"` / `"not-opened"` / `"n/a"`) derived from `windows_recommended` and `windows_physically_opened` (with `windows_opened` as fallback field name).

### Response Parser

`parse_investigation_response(raw_text: str) → dict[str, Any]`

Splits on `## HEADER` lines. Expected headers and output keys:

| Claude header | Output key |
|---|---|
| `## ACTIVITY SUMMARY` | `"activity_summary"` |
| `## INCONGRUITIES FOUND` | `"incongruities"` |
| `## DATA QUALITY ISSUES` | `"data_quality"` |
| `## SYSTEM ERRORS / WARNINGS` | `"errors_warnings"` |
| `## HYPOTHESES` | `"hypotheses"` |
| `## RECOMMENDED ACTIONS` | `"recommended_actions"` |
| `## ASSUMPTIONS & CONFIDENCE` | `"assumptions"` |

`"full_text"` always holds the complete `raw_text` value, regardless of header parsing. The `_flush()` closure cannot overwrite `"full_text"` because that key is not in `_header_map`; `full_text` is explicitly restored after the loop.

**Malformed response handling:** missing sections default to `""`, unknown headers are logged at DEBUG and discarded, parser never raises.

**Output schema:**

```python
{
    "activity_summary": str,
    "incongruities": str,
    "data_quality": str,
    "errors_warnings": str,
    "hypotheses": str,
    "recommended_actions": str,
    "assumptions": str,
    "full_text": str,  # always populated; holds complete raw Claude response
}
```

**Activity Summary (Issue #920, redesigned Issue #925):** Issue #920 first removed the
old `## INVESTIGATION SUMMARY` header (which conflated a plain activity account with
investigative synthesis) and replaced it with a fully deterministic, code-generated
`"activity_summary"` injected by `api.py` after parsing — a straight 1:1 restatement of
the Activity Record's rows, bulleted instead of tabled. In practice this still read as
the same jargon-heavy technical rows, and it also had a live-render bug (the SSE
`"done"` event was written to the client before the injection ran, so it only ever
appeared on history reopen, never in the live report).

Issue #925 restored `## ACTIVITY SUMMARY` as an **LLM-authored** section — the first
required output section, ahead of `INCONGRUITIES FOUND` — fed *only* by the
`ACTIVITY SESSIONS` context section (see [Activity Sessions Provider](#activity-sessions-provider)),
never the raw `ACTIVITY TIMELINE` table. The system prompt constrains it with an exact
output format (`<weekday> <month-day> <start> to <end>: <one sentence>`, one line per
session; the weekday and date since Issue #1674), a banned-terms
list (no `"setpoint:"`, no `"mode: X to Y"`, no raw snake_case event-type names), and an
embedded few-shot calibration example. Because it's an ordinary parsed LLM section
again, it streams live with the rest of the report — the SSE ordering bug from Issue
#920 no longer applies to the AI-success path; `api.py` no longer does any post-parse
injection at all for this field. `investigation_fallback()` still populates
`"activity_summary"` for the no-AI path, but now via a small, separate, deliberately
plain deterministic renderer (`build_activity_summary_narrative()`, rewritten in
`ai_skills_context.py` to consume `_group_timeline_sessions()`'s output) — not the
LLM's phrasing logic, preserving the fallback's Claude-independence.

**Issue #925 follow-up (v0.7.48) — two further gaps found using the shipped v0.7.47
feature live:**

1. **The live-render fix was incomplete.** `frontend/index.html` has three independent
   places that must agree on section names: `_INVESTIGATION_SECTION_DEFS`,
   `_formatInvestigationReport()`'s own `sections` list, and — the one the v0.7.47 fix
   missed — `_INVESTIGATION_HEADER_MAP`, used only by the live-streaming parser
   `_parseInvestigationSections()`. Without an `'ACTIVITY SUMMARY': 'activity_summary'`
   entry there, every line streamed under that header was attributed to a `null` key and
   silently dropped until the next recognized header (`## INCONGRUITIES FOUND`) arrived —
   matching the reported symptom exactly (nothing renders until Incongruities starts).
   Fixed by adding the missing entry; `tests/test_frontend_investigation_sections.py`
   asserts all three lists stay in agreement going forward.
2. **Content gaps in the generated prose**, addressed with a mix of a data fix and
   prompt-instruction fixes: (a) software-update lines omitted the version number even
   though it was already present in the underlying fact (`_render_system_restarted()`'s
   `ev_text`) — fixed by adding an explicit `_SYSTEM_PROMPT` rule requiring concrete
   identifiers to be stated plainly; (b) a fan timer's duration was genuinely being
   dropped by the `settings_text` exclusion above (not a phrasing issue) — fixed by the
   plain-fact whitelist; (c) a timer's expiration didn't reference its original duration
   — fixed by an explicit prompt rule tying an expiry sentence back to the earlier
   session's stated duration.

**Drift guardrail (Issue #925, detection only):** `parse_investigation_response()` calls
`_check_activity_summary_drift()` after parsing, which logs a WARNING if the parsed
`activity_summary` text contains banned substrings, snake_case-looking tokens, or lines
missing a leading weekday, date and time (Issue #1674; `Sat 11-21 10:53 AM`, `Sat Nov 21,
10:53 AM` also accepted) — visibility for iterating on prompt quality, never a rewrite or
rejection of the model's output.

### Fallback

`investigation_fallback(coordinator, **kwargs) → dict[str, Any]`

Deterministic scan without Claude. Checks:
- Event log for entries with "error" or "warning" in `type`, filtered to last `kwargs.get("hours", 48)` hours
- Last 14 daily records for `windows_recommended=True` AND `windows_opened=False` (non-compliant days)
- `get_compliance_summary()` cross-check: `window_compliance == 0.0` when a `low_window_compliance` suggestion exists
- `total_manual_overrides > 50` threshold check
- `frequent_overrides` suggestion evidence `override_count > 50` check

Returns the same 8-key schema as `parse_investigation_response`. `full_text` is `""` (no raw Claude response). `hypotheses` and `recommended_actions` note that AI was unavailable. `activity_summary` is populated via `build_activity_summary_narrative()` (Issue #925) rather than left empty — see [Activity Summary](#activity-sessions-provider) above.

---

## Invariants

1. **`async_execute()` never raises.** All exceptions inside context building, Claude calls, parsing, and fallback invocation are caught internally and surfaced as structured error dicts.

2. **The return dict from `async_execute()` always has exactly six keys.** All code paths — `"ai"`, `"fallback"`, `"error"` — produce `{success, source, data, error, input_context, raw_response}`.

3. **Skills never modify coordinator state.** Context builders read from `coordinator.data`, `coordinator.config`, and coordinator internal attributes. No skill writes to any coordinator field, no skill calls any coordinator method that has side effects. The coordinator's state before and after a skill execution is identical.

4. **Duplicate registration overwrites silently.** The registry does not enforce unique names at a type level; duplicate registration is a WARNING, not an error. The last `register()` call wins.

5. **Learning suggestion text and evidence ARE sent to Claude.** Corrected during Issue #563 doc convergence — this invariant previously claimed suggestion text was omitted, which was true only for the retired `activity_report` skill and was never true for `investigator` (the survivor): the `learning` provider's `ACTIVE SUGGESTIONS` sub-section includes each suggestion's full `text` and `evidence`. No suggestion-level filtering is currently applied.

6. **`ai_api_key` is not sent to Claude.** The `config` provider's config copy is `.pop()`-cleaned before serialisation. The original `coordinator.config` is not mutated (a copy is made via `dict(coordinator.config or {})`).

7. **Investigator context build failures are provider-local.** Each of the 16 registered context providers (added `activity_sessions`, Issue #925) is wrapped in its own `try/except`. A failure marks that provider's section as `"  unavailable"` but does not abort the others.

8. **`parse_investigation_response()` always preserves `full_text`.** The loop's `_flush()` closure cannot overwrite `full_text` because it is not in `_header_map`; after the loop, `sections["full_text"] = raw_text` is re-assigned unconditionally.

---

## State Transitions

The registry itself is stateless with respect to skill execution (no execution queue, no locking). The only state mutation is `_skills: dict` which changes only on `register()`.

The execution pipeline has no persistent state. From the registry's perspective, each `async_execute()` call is independent — there is no concept of a "running" or "queued" execution.

---

## Error Conditions

| Failure | Handling | Caller receives |
|---|---|---|
| Unknown skill name | `_error_result("Unknown skill: {name}")` returned | `{success: False, source: "error", data: {}, error: "Unknown skill: ...", input_context: "", raw_response: ""}` |
| Context builder raises | Fallback invoked if defined; `_error_result()` otherwise | `{success: True/False, source: "fallback"/"error", ...}` |
| Claude API fails (`response.success=False`) | Fallback invoked if defined; `_error_result()` otherwise | `{success: True/False, source: "fallback"/"error", ...}` |
| Response parser raises | Fallback invoked if defined; `_error_result()` otherwise | `{success: True/False, source: "fallback"/"error", ...}` |
| Fallback raises | `_error_result("Both AI and fallback failed for {name}")` | `{success: False, source: "error", data: {}, error: "Both AI and fallback failed...", ...}` |
| Malformed Claude response (missing sections) | Parser returns dict with missing keys defaulted to `""` | `{success: True, source: "ai", data: {...sections...}}` — no error, partial data |

---

## Code Reference

- [`AISkillDefinition`](../custom_components/climate_advisor/ai_skills.py#L22) — dataclass definition
- [`AISkillRegistry.register()`](../custom_components/climate_advisor/ai_skills.py#L41) — registration with duplicate overwrite
- [`AISkillRegistry.get()`](../custom_components/climate_advisor/ai_skills.py#L38) — lookup returning `None` on miss
- [`AISkillRegistry.async_execute()`](../custom_components/climate_advisor/ai_skills.py#L56) — full execution pipeline
- [`_run_fallback()`](../custom_components/climate_advisor/ai_skills.py#L148) — fallback invocation with exception guard
- [`_error_result()`](../custom_components/climate_advisor/ai_skills.py#L313) — standard error dict builder
- [`async_build_investigator_context()`](../custom_components/climate_advisor/ai_skills_investigator.py) — thin orchestrator calling `ContextProviderRegistry.select(focus)`
- [`parse_investigation_response()`](../custom_components/climate_advisor/ai_skills_investigator.py) — eight-section + `full_text` response parser
- [`_check_activity_summary_drift()`](../custom_components/climate_advisor/ai_skills_investigator.py) — post-parse drift guardrail for `## ACTIVITY SUMMARY` (Issue #925, detection/logging only)
- [`_extract_plain_facts()`](../custom_components/climate_advisor/ai_skills_context.py) — narrow whitelist pulling non-jargon facts (timer duration, remote speed) out of `settings_text` for `event_lines` (Issue #925 follow-up)
- [`investigation_fallback()`](../custom_components/climate_advisor/ai_skills_investigator.py) — deterministic fallback scan
- [`register_investigator_skill()`](../custom_components/climate_advisor/ai_skills_investigator.py) — registers the sole skill, no per-skill config overrides
- [`ContextProviderRegistry`](../custom_components/climate_advisor/ai_skills_context.py) — provider registration, priority sort, `focus`-tag filtering (`select()`)
- [`build_event_log_context()`](../custom_components/climate_advisor/ai_skills_context.py) — `EVENT LOG` + `TIMING CORRELATIONS` + `KNOWN OVERRIDE FALSE POSITIVES` + `RESTART HISTORY`
- [`_build_known_override_false_positives()`](../custom_components/climate_advisor/ai_skills_context.py) — Issue #205 deterministic false-positive detector (Issue #563)
- [`_build_restart_summary()`](../custom_components/climate_advisor/ai_skills_context.py) — restart-cause-filtered history (Issue #563)
- [`search_records()`](../custom_components/climate_advisor/fix_history.py) — relevance-ranked + not-yet-deployed fix-history selection, streamed from `fix_history.jsonl` (Issue #702; replaces the removed `_select_relevant_fixes()`/`_release_note_bullet()`, Issue #563)
- [`build_state_cross_validation_context()`](../custom_components/climate_advisor/ai_skills_context.py) — ported from the retired activity context (Issue #563)
- [`build_override_details_context()`](../custom_components/climate_advisor/ai_skills_context.py) — ported, includes Issue #321 stuck-grace detection (Issue #563)
- [`build_daily_summaries_context()`](../custom_components/climate_advisor/ai_skills_context.py) — ported, `hours > 36` only (Issue #563)
- [`build_activity_timeline_context()`](../custom_components/climate_advisor/ai_skills_context.py) — deterministic timeline table, ported (Issue #563)
- [`build_activity_sessions_context()`](../custom_components/climate_advisor/ai_skills_context.py) — gap-bounded session grouping, the LLM's sole input for `## ACTIVITY SUMMARY` (Issue #925)
- [`_group_timeline_sessions()`](../custom_components/climate_advisor/ai_skills_context.py) — session-grouping core, shares `_render_timeline_events()` with `build_event_timeline_table()` (Issue #925)
- [`build_activity_summary_narrative()`](../custom_components/climate_advisor/ai_skills_context.py) — deterministic no-AI-fallback `activity_summary` renderer (Issue #925; was the primary implementation under Issue #920)
