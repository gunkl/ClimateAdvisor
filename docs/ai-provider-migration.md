<!-- Nav: ← [AI Integration Brief](ai-integration.md) | ↔ [Built-in Claude removal](builtin-claude-removed.md) · [AI client spec](claude-api-spec.md) -->

# AI Provider Migration — Owner's Live-House Test (Issue #1336)

**What the occupant experiences.** An install that used built-in Claude (removed in 0.9.101,
[Issue #1650](builtin-claude-removed.md)) moves to Home Assistant's AI Task. After the move, the
AI Investigator gives the same sectioned report in the same language, from the same Claude
model, through HA's Anthropic integration. Climate Advisor no longer holds the key. This
checklist proves that on a real house. The owner's own install was the first to move; the
baseline measurement in the original step 1 needed built-in Claude's DEBUG token logs and can
no longer be taken.

## Anchors

| Question | Short answer | → Full answer |
|---|---|---|
| What is the one setting most likely to go wrong? | HA's Anthropic AI Task subentry in *Recommended model settings* mode saves no `max_tokens`, so it runs at 3000. Untick it and set 8192 or more. | [Step 2](#2-set-the-subentrys-limits) |
| How is the warning path tested? | Set max tokens to 3000, check the save-time and pre-run warnings appear, press *Run anyway*, check the cut-short notice or the fallback, then restore 8192. | [Step 4](#4-negative-check-a-too-small-limit) |
| Where do the results go? | A comment on Issue #1336, after the owner's OK to post. | [Step 6](#6-record-the-results) |

## Checklist

### 1. Add HA's Anthropic integration and an AI Task

- [ ] **Settings > Devices & services > Add integration > Anthropic**, with the owner's API key.
- [ ] Add an **AI Task** subentry to it. Note the new `ai_task.*` entity id.

### 2. Set the subentry's limits

- [ ] **Untick *Recommended model settings*.** In recommended mode the subentry is saved
      without `max_tokens`, so it runs at the 3000 default.
- [ ] Choose the **same Claude model** as today.
- [ ] Set **max tokens to 8192 or more**.
- [ ] Set **thinking effort to medium**.

### 3. Choose the entity in Climate Advisor

- [ ] In **any** zone's **Configure > AI settings** (they apply to all zones), choose the
      new `ai_task.*` entity.
- [ ] Check that the "Built-in Claude was removed" Repairs issue (`builtin_claude_removed`)
      clears (on the setup after the choice).
- [ ] Check that no limit warning shows on save (`ai_limits_warning` step) or before a run.
- [ ] Check that every zone shows the same AI settings and the same AI status.

### 4. Negative check: a too-small limit

- [ ] Set the subentry's max tokens to **3000**.
- [ ] Save AI settings again: the save-time warning lists `max_tokens` 3000 against 8192 for
      the Anthropic integration. Saving still succeeds.
- [ ] Start an investigation: the pre-run warning appears with *Run anyway* / *Cancel*.
- [ ] Press **Run anyway**: the run ends in the "cut short" notice or the non-AI fallback
      with the output-limit notice (`error_code` `ai_output_limit`).
- [ ] Restore max tokens to **8192 or more**.

### 5. Repeat and compare

- [ ] Run the **24 h** and **7-day** investigations again, in **English**.
- [ ] Switch the HA language to one non-English language and run them again.
- [ ] Check every section is present, the occupant-facing sections are in the chosen language
      and the citations are still there (compare with an earlier report in the zone's report
      history, if you have one).
- [ ] Read tokens and cost from the Anthropic console's usage page: it is now the only record.

### 6. Record the results

- [ ] Write up any change to the 8192 / 16k figures, the negative check and the comparison.
- [ ] Post them as a comment on Issue #1336 **only after the owner's OK to post**.

## What this checklist does not cover

- **Other providers** (OpenAI, Google, Ollama, OpenRouter) are covered by the unit and
  real-HA tests with a fake AI Task entity, not by the live house.
- **Built-in Claude** is gone (0.9.101); see [Built-in Claude removal](builtin-claude-removed.md).

## Disclosure Path

← Tier 2 parent: [AI Integration Brief](ai-integration.md)
↔ [Built-in Claude removal](builtin-claude-removed.md) · [AI client spec](claude-api-spec.md) · [REST API: ai_limits](rest-api.md#get-apiclimate_advisorai_limits-issue-1336)

## The stored Claude key (security hardening)

Every start of the integration removes the stored Claude API key from every zone, including zones disabled during the
upgrade. A disabled zone that is still below config entry version 22 keeps its other settings and its version (Home
Assistant does not migrate a disabled entry, so its upgrade runs when it is enabled) and only has the key replaced by
the marker `removed`; the upgrade still reads "a key was there" to decide on the Repairs notice. The scrub runs from
`async_setup`, which Home Assistant calls when any zone starts: if every zone is disabled, nothing runs until one is
enabled. Revoke the old key at console.anthropic.com if it is no longer used.
