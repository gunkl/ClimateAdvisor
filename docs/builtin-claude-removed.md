<!-- Nav: ← [AI Integration Brief](ai-integration.md) | ↔ [AI provider migration](ai-provider-migration.md) -->

# Removed: Built-in Claude (Issues #1336, #1650)

**What the occupant experiences.** Built-in Claude (an Anthropic API key pasted into Climate
Advisor's AI settings) was deprecated in 0.9.51 and removed in 0.9.101. If you used it, your AI
stays on after the upgrade but runs through a Home Assistant AI Task entity, and Climate
Advisor deletes the key it stored. A notice in **Settings > Repairs** asks you to choose an AI
Task entity. Until you do, the Investigator uses Home Assistant's preferred AI Task entity if
you have set one. If not, **Investigate** shows a notice asking you to choose an AI Task entity,
and no AI report is written on its own.

## Anchors

| Question | Short answer | → Full answer |
|---|---|---|
| What happens to my install when I upgrade to 0.9.101? | Config entry migration v22 removes the API key and the other built-in Claude settings and raises the Repairs notice. AI stays on, with no AI Task entity chosen. | [What the upgrade does](#what-the-upgrade-does) |
| Does Climate Advisor still hold my Claude key? | No. The v22 migration deletes it from every zone's entry and from the v21 backup copy of a zone's own settings. | [What the upgrade does](#what-the-upgrade-does) |
| How do I keep using Claude? | Add HA's Anthropic integration and an AI Task, untick *Recommended model settings*, set max tokens to 8192 or more and thinking effort to medium, then choose the AI Task entity in Climate Advisor's AI settings. | [How to move](#how-to-move) |
| What do I lose by moving? | Live streaming of the report, Climate Advisor's cost figure and monthly budget, and the "partial report" flag. | [What changed](#what-changed) |

## What the upgrade does

Config entry version 21 becomes 22, one zone at a time (`__init__.py`, `_migrate_ai_settings_v22`):

- **Deleted from every zone's data:** `ai_provider`, `ai_api_key`, `ai_model`, `ai_reasoning_effort`,
  `ai_max_tokens`, `ai_temperature`, `ai_monthly_budget`, and the three `ai_investigator_*` model,
  reasoning and token keys that nothing has read since Issue #563. The same keys are removed from
  the `ai_settings_backup_1336` copy that migration v21 kept of a zone's own original settings
  (so a second key held there is gone too).
- **Kept:** `ai_enabled`, `ai_task_entity`, the daily request limits and the investigator
  switch and limit, and every other setting.
- **A zone that had built-in Claude selected, AI on, and a key:** AI stays on, now on AI Task
  with `ai_task_entity` empty (Home Assistant's preferred AI Task entity; with none set,
  Investigate shows the "choose an AI Task entity" notice, `ai_task_no_entity`). A persistent Repairs issue `builtin_claude_removed` ("Built-in Claude was removed")
  is raised and a WARNING is logged. The issue clears on a later setup once every zone has AI
  off or an AI Task entity chosen, or Home Assistant has a preferred AI Task entity.
- **A zone that had built-in Claude selected and AI on, but no key:** it was not running AI, so
  `ai_enabled` becomes off. No Repairs issue.
- **A zone already on AI Task, or with AI off:** only the dead keys are deleted.

The config entry moves to version 22. Downgrading is not supported.

The saved request history and daily counters carry over; the `monthly_cost` and `budget_month`
values in the state file are ignored from then on.

## How to move

1. In Home Assistant, **Settings > Devices & services > Add integration > Anthropic**, and
   enter your API key.
2. Add an **AI Task** to it.
3. Click **Configure** on the AI Task, then **untick "Recommended model settings".** That mode saves no max tokens, so it runs at the
   default of **3000**, which is too small for a full report. Then:
   - choose the same Claude model you used before;
   - set **max tokens to 8192** or more;
   - set **thinking effort to medium**.
4. In Climate Advisor, **Configure > AI settings** in any zone (the settings apply to all
   zones), choose the new `ai_task.*` entity.
5. Reload the zone (Repairs shows "reload needed"). The Repairs notice clears.

Your Anthropic account stays the same; usage and cost now show only on the Anthropic
console's usage page. The owner's full test checklist is in
[AI provider migration](ai-provider-migration.md).

## What changed

| | Built-in Claude (removed) | Anthropic through HA's AI Task |
|---|---|---|
| Where the key lives | Climate Advisor's AI settings | HA's Anthropic integration |
| The report | Wrote itself live | Appears all at once when done |
| Cost and monthly budget in Climate Advisor | Yes | No (use the Anthropic console) |
| A report that runs out of room | Kept and marked cut short | Anthropic raises an error: Investigate shows a notice naming max tokens instead of a report |
| Daily request limits, circuit breaker, fallback report | Yes | Yes, unchanged |
| Reasoning | Climate Advisor's setting (low or medium) | The integration's thinking effort (set medium) |
| Model, creativity | Climate Advisor's AI settings | The AI Task's own options |
| Limit check before a run | `ai_max_tokens` | The subentry's `max_tokens` |

For the quality scale, removing the only library (`anthropic`) made the Platinum rules
`async-dependency` and `inject-websession` exempt (Issue #1650).

Requirements and the reasons behind them: [AI Integration: provider requirements](ai-integration.md#provider-requirements-issue-1336).

## Disclosure Path

← Tier 2 parent: [AI Integration Brief](ai-integration.md)
↔ [AI provider migration](ai-provider-migration.md) · [HA Boundary Exceptions](HA-BOUNDARY-EXCEPTIONS.md#3-ai-task-generate-data-and-the-limit-lookup-issue-1336)
