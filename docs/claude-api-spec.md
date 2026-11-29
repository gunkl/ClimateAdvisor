<!-- Nav: ← Context: [AI Integration Brief](ai-integration.md) | → Detail: [claude_api.py](../custom_components/climate_advisor/claude_api.py) | ↔ Related: [ai-skills-spec.md](ai-skills-spec.md) -->

# AI Client — Territory Spec (Tier 3)

**Issue #1650:** the built-in Anthropic client was removed in 0.9.101. `ClaudeAPIClient` (the class
and the module `claude_api.py` keep their old names) is now only the AI Task client: it calls
Home Assistant's `ai_task.async_generate_data` and wraps the call in a circuit breaker, daily
request limits and a metadata-only request history. Earlier versions of this spec described
the retry loop, model capability table, cost estimate and monthly budget; they are gone with the
Anthropic SDK.

## Anchors

| Question | Short answer | → Full answer |
|---|---|---|
| What transitions the circuit breaker from `"open"` to `"half_open"`, and how many probe requests are allowed? | After `AI_CIRCUIT_BREAKER_COOLDOWN_SECONDS` (300 s), detected by `_check_circuit_breaker()`. The guard is soft: concurrent callers in `"half_open"` all pass; either outcome of the first leaves the state. | [Circuit Breaker State Machine](#circuit-breaker-state-machine) |
| What does `async_request()` return when the circuit is open, and does it update any counters? | `ClaudeResponse(success=False, circuit_open=True)`. No counter, history entry or network call. | [`async_request()` Contract](#async_request-contract) |
| Is there a retry? | No. A provider that fails at its output limit fails the same way again, and `ai_task` can take up to `AI_TASK_TIMEOUT_SECONDS` (300 s) per attempt. | [The call](#the-call) |
| Which `error_code` does a failed AI Task call get? | By translation key or message: `ai_output_limit`, `ai_context_limit`, `ai_task_no_entity`, else `ai_provider_error`. | [Error Classification](#error-classification) |
| Is there a cost figure or monthly budget? | No (removed in 0.9.101). AI Task reports no token usage to callers; spending limits are the provider's. | [What the client does not do](#what-the-client-does-not-do) |
| Is there one client per zone? | No, one per install: `hass.data[f"{DOMAIN}_ai"]["client"]`, shared by every zone's coordinator. | [One shared client per install](#one-shared-client-per-install-issue-1336) |

## Scope

- **File:** `custom_components/climate_advisor/claude_api.py`
- **Primary entry points:** `ClaudeAPIClient.async_request()`, `ClaudeAPIClient.async_request_streaming()`
- Supporting types: `ClaudeResponse`, `AIProviderError`, `_CircuitBreaker`, `_RateLimitCounters`; the helpers `classify_ai_task_error()`, `output_language_instruction()`.

Not covered here: the `AISkillRegistry` / `AISkillDefinition` pipeline ([ai-skills-spec.md](ai-skills-spec.md)) and the context assembly of the `investigator` skill.

---

## Pre-conditions

For `async_request()` to reach the AI Task call:

1. `self._circuit_breaker.state` is `"closed"` or `"half_open"` (`_check_circuit_breaker()`).
2. The daily counter for `triggered_by` (`"auto"` or `"manual"`) is below its configured cap (`_check_rate_limit()`).
3. `self.hass` is set (the coordinator sets it when it takes the shared client). Without it the call fails with `ai_provider_error`.
4. `manifest.json` lists `"after_dependencies": ["ai_task"]`, so `ai_task` is set up first when the occupant has it.

No API key is needed: the AI Task entity's own integration holds the credentials. An empty `ai_task_entity` is valid and means Home Assistant's preferred AI Task entity.

## Post-conditions

After a successful `async_request()` (`response.success = True`):

1. The breaker is `"closed"` and `consecutive_failures` is `0`.
2. `auto_requests_today` or `manual_requests_today` has incremented by 1 (by `triggered_by`).
3. `_total_requests` has incremented by 1 and `_last_request_time` holds `time.time()`.
4. A metadata-only entry (timestamp, skill name, latency, success, error; no content) is appended to `request_history`, which is capped at `AI_REQUEST_HISTORY_CAP`.

After a failed request (`success = False`): `consecutive_failures` and `_error_count` increment by 1; at `AI_CIRCUIT_BREAKER_THRESHOLD` (5) the breaker opens and `opened_at` is set; `_total_requests` increments and a history entry with `success=False` and the error string is appended. The response carries `error_code`.

**Exception:** a guard rejection (circuit open, rate limited) updates nothing but the log.

## Invariants

1. **Guard order is fixed:** circuit breaker, then daily rate limit, then the call.
2. **`async_request()` never raises.** Every provider failure, a timeout included, becomes a `ClaudeResponse` with `success=False`. (`async_request_streaming()` raises by design, see below.)
3. **`success` is mutually exclusive with `circuit_open` and `rate_limited`.** Both are synthetic pre-flight rejections.
4. **Every AI Task failure carries an `error_code`** from the four `AI_ERROR_*` codes; none is left unclassified.
5. **Daily counters reset at most once per calendar day** (`_reset_daily_counters_if_needed()` at the top of `async_request()` and `get_status()`).
6. **The circuit breaker failure counter is never decremented.** It is zeroed on success or incremented on failure.
7. **Request history is capped** by `deque(maxlen=AI_REQUEST_HISTORY_CAP)` and never holds prompt or reply content.
8. **One client per install.** Every zone's `coordinator.claude_client` is the same object, so the breaker, the daily counters and the history are install-wide.

---

## Circuit Breaker State Machine

`_CircuitBreaker` holds three fields: `state: str`, `consecutive_failures: int`, `opened_at: float` (monotonic timestamp, `0.0` when unused).

| From state | Trigger | To state | Side effects |
|---|---|---|---|
| `"closed"` | `consecutive_failures` reaches `AI_CIRCUIT_BREAKER_THRESHOLD` (5) after a failed call | `"open"` | `opened_at = time.monotonic()`; logs ERROR with failure count |
| `"open"` | `time.monotonic() - opened_at >= AI_CIRCUIT_BREAKER_COOLDOWN_SECONDS` (300 s), detected in `_check_circuit_breaker()` | `"half_open"` | Logs INFO; requests are allowed through |
| `"open"` | Cooldown has NOT elapsed | `"open"` (no change) | `_check_circuit_breaker()` returns `False`; `async_request()` returns `ClaudeResponse(circuit_open=True)` |
| `"half_open"` | Request succeeds | `"closed"` | `consecutive_failures = 0`; logs INFO "reset to closed" |
| `"half_open"` | Request fails | `"open"` (if `consecutive_failures >= threshold`) | `consecutive_failures += 1`; `opened_at` reset |
| Any | `update_config()` called | unchanged | A config update does not reset the breaker |

`_check_circuit_breaker()` returns `True` for both `"closed"` and `"half_open"`. The "single probe" behaviour emerges because either outcome of the first request leaves `"half_open"`; a second concurrent call also passes the guard, so concurrent callers are not strictly serialized.

---

## `async_request()` Contract

```python
async def async_request(self, system_prompt: str, user_message: str, *, triggered_by: str = "manual") -> ClaudeResponse
```

Guard sequence:

1. `_reset_daily_counters_if_needed()`
2. `_check_circuit_breaker()` → `False`: `ClaudeResponse(success=False, circuit_open=True, error="Circuit breaker open")`
3. `_check_rate_limit(triggered_by)` → `False`: `ClaudeResponse(success=False, rate_limited=True, error="Rate limit exceeded")`
4. The AI Task call, then the success or failure bookkeeping in the post-conditions.

### The call

```python
async with asyncio.timeout(AI_TASK_TIMEOUT_SECONDS):  # 300 s; ai_task has no timeout of its own
    result = await homeassistant.components.ai_task.async_generate_data(
        hass,
        task_name=AI_TASK_NAME,  # "Climate Advisor investigation"
        entity_id=config[CONF_AI_TASK_ENTITY] or None,  # None = HA's preferred AI Task entity
        instructions=system_prompt + "\n\n" + user_message,
    )
```

- No `structure`: `result.data` is plain text, which `parse_investigation_response` splits as before.
- `instructions` carries Climate Advisor's whole system prompt, including the `=== OUTPUT LANGUAGE ===` block, because AI Task always uses HA's fixed system prompt with `language=None`.
- The model, maximum tokens and reasoning effort are the provider's own settings (see [Provider requirements](ai-integration.md#provider-requirements-issue-1336)); the client sends none of them.
- `ai_task` is imported inside the call, so an install without it still loads Climate Advisor.

An empty reply is a failure (`ai_provider_error`, "AI Task returned an empty reply").

### Streaming

`async_request_streaming()` runs the same guards and call, then yields one `{"type": "text", "text": <the whole reply>}` event: AI Task has no stream for callers. A guard rejection raises `RuntimeError`; a failed call raises `AIProviderError` (it carries the `error_code`, which the SSE `error` event forwards). The breaker, the counters and the history are updated as for `async_request()`.

### Error Classification

Every `HomeAssistantError` (which also covers `ServiceValidationError`) is classified by its translation key or message:

| Provider error (HA 2026.10.4) | `error_code` | Constant | What the occupant is told |
|---|---|---|---|
| Anthropic translation key `response_max_tokens`; OpenAI "max output tokens" | `ai_output_limit` | `AI_ERROR_OUTPUT_LIMIT` | The provider stopped at its output limit; raise max tokens to at least 8192 in that integration |
| Anthropic translation key `response_context_window_exceeded` | `ai_context_limit` | `AI_ERROR_CONTEXT_LIMIT` | The request did not fit the model's context window; it needs at least 16k tokens |
| "No entity_id provided and no preferred entity set" (2026.10.4), a `KeyError` or `ImportError` (no `ai_task`), or translation key `no_entity` (HA `dev`, **[unverified against a release]**) | `ai_task_no_entity` | `AI_ERROR_NO_ENTITY` | Choose an AI Task entity in AI settings, or set a default under Settings > System > AI |
| Anything else, a timeout included | `ai_provider_error` | `AI_ERROR_PROVIDER` | The AI provider failed; the fallback report is shown |

Providers other than Anthropic and OpenAI were not checked for their output-limit errors, so theirs land in `ai_provider_error`. The pre-run limit check and the `cut_short` notice cover that gap.

### What the client does not do

- No retry, no model fallback, no model list, no request shaping (thinking, temperature): those belonged to the removed Anthropic SDK client.
- No cost estimate and no monthly budget: the result carries no token usage. `get_status()` has no cost, model or provider fields.
- No stop reason: a reply that ran out of room raises in HA's Anthropic and OpenAI integrations (`ai_output_limit`), and one that came back missing sections is flagged by the pipeline (`cut_short`, [ai-skills-spec.md](ai-skills-spec.md#cut-short-and-error-codes-issue-1336)).
- No write to the provider's integration; the only other read is the limit lookup in `ai_limits.py` ([boundary exception §3](HA-BOUNDARY-EXCEPTIONS.md#3-ai-task-generate-data-and-the-limit-lookup-issue-1336)).

---

## Rate Limiting

Three independent daily counters exist:

| Counter | Config cap key | Default | Scope |
|---|---|---|---|
| `auto_requests_today` | `CONF_AI_AUTO_REQUESTS_PER_DAY` | 5 | `triggered_by="auto"` calls to `async_request()` |
| `manual_requests_today` | `CONF_AI_MANUAL_REQUESTS_PER_DAY` | 20 | `triggered_by="manual"` calls to `async_request()` |
| `_investigator_requests_today` | `CONF_AI_INVESTIGATOR_RPD` | 3 | Checked by `check_investigator_rate_limit()` only; not checked in `async_request()` |

The first two are zeroed by `_reset_daily_counters_if_needed()` when `date.today() != counter_date`. The investigator counter uses a separate UTC-date string (`_reset_investigator_counter_if_needed()`). `check_investigator_rate_limit()` also verifies `CONF_AI_INVESTIGATOR_ENABLED`; if disabled it returns `(False, "Investigative agent is not enabled")`.

## `ClaudeResponse` Data Class

| Field | Type | Meaning |
|---|---|---|
| `success` | `bool` | The call returned a non-empty reply |
| `content` | `str` | Reply text (empty on failure) |
| `latency_ms` | `float` | Time spent in the call (0.0 for a guard rejection) |
| `error` | `str \| None` | Plain-English error |
| `rate_limited` | `bool` | Guard rejection: daily limit |
| `circuit_open` | `bool` | Guard rejection: circuit breaker |
| `error_code` | `str \| None` | Stable `AI_ERROR_*` code the occupant is told about |

## Initialization and Configuration

### One shared client per install (Issue #1336)

The client is created once per install, by the first zone whose entry data has AI enabled (`ai_settings_sync.is_ai_configured()`), and stored with the skill registry in `hass.data[f"{DOMAIN}_ai"] = {"client": ClaudeAPIClient, "skills": AISkillRegistry}`. Every zone's `coordinator.claude_client` / `coordinator.ai_skills` point at those objects, and the coordinator sets `client.hass`. A later zone's setup or reload calls `update_config()` with its own entry data (identical on every entry), and a zone that sets up with AI off refreshes the shared client's config too, so `get_status()` reports `disabled`. The constructor does no blocking I/O, so it runs on the event loop.

`__init__()` reads no config key. The settings are read lazily from `self._config` (the zone's entry data, by reference): `ai_enabled`, `ai_task_entity`, the three daily limits and `ai_investigator_enabled`.

### `get_status()`

Returns `status` (`disabled` when AI is off; `circuit_open`; `inactive` when `hass` is unset; `error` when the last request failed; else `active`), `error_count`, `total_requests`, `last_request_time`, `ai_task_entity`, `circuit_breaker_state`, the three daily counters and the investigator limit and switch.

### Persistence

`get_persistent_stats()` returns the counters (`total_requests`, `error_count`, the two daily counters, `counter_date`, the investigator counter and its date). `restore_persistent_stats()` reads them back (missing keys default to zero; the `monthly_cost` and `budget_month` keys that 0.9.96 and earlier wrote are ignored) and applies the daily reset if Home Assistant restarted after midnight. Only the first zone to restore applies them (`stats_restored`).

## Error Conditions

| Failure | Where detected | Handling | Caller receives |
|---|---|---|---|
| Circuit breaker open | `async_request()` pre-flight | Immediate return; no call | `ClaudeResponse(success=False, circuit_open=True)` |
| Daily rate limit reached | `async_request()` pre-flight | Immediate return; no call | `ClaudeResponse(success=False, rate_limited=True)` |
| Client not attached to Home Assistant (`hass` is `None`) | AI Task call | Failure path | `error_code="ai_provider_error"` |
| Provider stopped at its output limit | AI Task call | Classified; failure path (breaker, fallback) | `error_code="ai_output_limit"` |
| Context window exceeded | AI Task call | Same | `error_code="ai_context_limit"` |
| No entity picked and no preferred entity set, or no `ai_task` | AI Task call | Same | `error_code="ai_task_no_entity"` |
| Timeout after `AI_TASK_TIMEOUT_SECONDS`, empty reply, any other error | AI Task call | Same | `error_code="ai_provider_error"` |
| `restore_persistent_stats()` with a bad `counter_date` string | `date.fromisoformat()` | `counter_date = date.today()` | Counter starts fresh for the day |

---

## Code Reference

- `ClaudeAPIClient.async_request` — main public entry point; guard sequence and bookkeeping
- `ClaudeAPIClient.async_request_streaming` — the same guards and call, yielding one text event
- `ClaudeAPIClient._async_ai_task_call` — the one AI Task call; never raises
- `classify_ai_task_error` — maps a provider failure to the `AI_ERROR_*` code
- `ClaudeAPIClient._check_circuit_breaker` — state machine query; `"open"` → `"half_open"` on cooldown expiry
- `ClaudeAPIClient._check_rate_limit` / `check_investigator_rate_limit` — daily counter checks
- `ClaudeAPIClient.update_config` — replaces the config; a zone's setup or reload calls it on the shared client
- `ClaudeAPIClient.get_persistent_stats` / `restore_persistent_stats` — counters across restarts
- [`ai_limits.async_read_limits`](../custom_components/climate_advisor/ai_limits.py) — provider limit reader shared by the options flow and `GET ai_limits`

---

## Disclosure Path

← Tier 2 parent: [AI Integration Brief](ai-integration.md)
↔ [AI Skills Framework spec](ai-skills-spec.md) · [AI provider migration](ai-provider-migration.md) · [Built-in Claude removal](builtin-claude-removed.md)
