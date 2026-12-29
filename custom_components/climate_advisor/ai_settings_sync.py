"""Install-wide AI settings (Issue #1336).

Climate Advisor has one config entry per zone and no install-level entry. AI settings are
install-wide by keeping the same values on every zone's entry:

- ``async_copy_to_other_entries()`` copies the AI step's saved values to every other zone
  when the occupant saves the AI step in any zone.
- ``pick_install_ai_values()`` and ``unified_entry_data()`` (with ``provider_of()`` and the other
  legacy helpers) exist only for the config entry v20 -> v21 migration, which chose the values
  for the whole install from every zone's original values (the stably-first zone with AI
  configured wins) and backed up a zone's own differing values under ``AI_SETTINGS_BACKUP_KEY``.
  Built-in Claude is gone (Issue #1650); the v22 migration removes its settings.

Stable order is ``hass.config_entries.async_entries(DOMAIN)``, the same order
``zone_registry.get_default_coordinator()`` / ``list_zones()`` /
``default_briefing_notifications_enabled()`` use.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from typing import Any

from homeassistant.core import HomeAssistant, callback

from .const import (
    AI_BACKEND_OPENAI_COMPATIBLE,
    AI_PROVIDER_BUILTIN_CLAUDE,
    AI_PROVIDER_HA_AI_TASK,
    AI_RETIRED_KEYS,
    AI_SETTINGS_BACKUP_KEY,
    CONF_AI_API_KEY,
    CONF_AI_AUTO_REQUESTS_PER_DAY,
    CONF_AI_BACKEND,
    CONF_AI_ENABLED,
    CONF_AI_ENDPOINT_API_KEY,
    CONF_AI_ENDPOINT_MAX_TOKENS,
    CONF_AI_ENDPOINT_MODEL,
    CONF_AI_ENDPOINT_URL,
    CONF_AI_INVESTIGATOR_ENABLED,
    CONF_AI_INVESTIGATOR_RPD,
    CONF_AI_MANUAL_REQUESTS_PER_DAY,
    CONF_AI_PROVIDER,
    CONF_AI_TASK_ENTITY,
    DOMAIN,
)

# Every key the AI settings step owns. These are kept identical on every zone's entry.
AI_SHARED_KEYS: tuple[str, ...] = (
    CONF_AI_ENABLED,
    CONF_AI_BACKEND,
    CONF_AI_TASK_ENTITY,
    CONF_AI_ENDPOINT_URL,
    CONF_AI_ENDPOINT_MODEL,
    CONF_AI_ENDPOINT_API_KEY,
    CONF_AI_ENDPOINT_MAX_TOKENS,
    CONF_AI_AUTO_REQUESTS_PER_DAY,
    CONF_AI_MANUAL_REQUESTS_PER_DAY,
    CONF_AI_INVESTIGATOR_ENABLED,
    CONF_AI_INVESTIGATOR_RPD,
)

# The keys the v21 migration unified: today's keys and the retired ones it still has to carry.
V21_SHARED_KEYS: tuple[str, ...] = AI_SHARED_KEYS + AI_RETIRED_KEYS


def extract_ai_values(data: Mapping[str, Any], keys: tuple[str, ...] = AI_SHARED_KEYS) -> dict[str, Any]:
    """The AI keys present in ``data`` (absent keys are left out, not defaulted)."""
    return {key: data[key] for key in keys if key in data}


def original_ai_values(data: Mapping[str, Any]) -> dict[str, Any]:
    """An entry's AI values from before unification: its backup if it has one, else its current values."""
    backup = data.get(AI_SETTINGS_BACKUP_KEY)
    if isinstance(backup, Mapping):
        return dict(backup)
    return extract_ai_values(data, V21_SHARED_KEYS)


def provider_of(values: Mapping[str, Any]) -> str:
    """The provider these values select (v21/v22 migrations only, and the backend choice).

    The live ``ai_backend`` key wins (``openai_compatible`` for the direct endpoint);
    without one, the retired ``ai_provider`` is read, and a key means built-in Claude.
    """
    backend = values.get(CONF_AI_BACKEND)
    if backend in (AI_PROVIDER_HA_AI_TASK, AI_BACKEND_OPENAI_COMPATIBLE):
        return str(backend)
    provider = values.get(CONF_AI_PROVIDER)
    if provider in (AI_PROVIDER_HA_AI_TASK, AI_PROVIDER_BUILTIN_CLAUDE, AI_BACKEND_OPENAI_COMPATIBLE):
        return str(provider)
    return AI_PROVIDER_BUILTIN_CLAUDE if values.get(CONF_AI_API_KEY) else AI_PROVIDER_HA_AI_TASK


def is_ai_configured(values: Mapping[str, Any]) -> bool:
    """AI is on. AI Task needs nothing else here: an empty entity means Home Assistant's preferred one."""
    return bool(values.get(CONF_AI_ENABLED))


def was_ai_configured_v21(values: Mapping[str, Any]) -> bool:
    """AI was on and usable under the v21 rules: built-in Claude needed a key (v21 migration only)."""
    if provider_of(values) == AI_PROVIDER_BUILTIN_CLAUDE:
        return bool(values.get(CONF_AI_ENABLED)) and bool(values.get(CONF_AI_API_KEY))
    return is_ai_configured(values)


def comparable_ai_values(values: Mapping[str, Any]) -> dict[str, Any]:
    """Values as the v21 migration compares them: the retired keys left out, an unset AI Task entity as "".

    A zone that migrated to v22 first holds its values already scrubbed of the retired keys (Issue #1650). A sibling
    still on v20 must not see that as a different setting (a false "AI settings now apply to all zones" notice and a
    needless backup), and a retired key is deleted anyway, so it can never be a difference worth reporting.
    """
    out = {k: v for k, v in values.items() if k not in AI_RETIRED_KEYS}
    out.setdefault(CONF_AI_TASK_ENTITY, "")
    return out


def pick_install_ai_values(
    entries_data: Iterable[Mapping[str, Any]],
    normalize: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> tuple[dict[str, Any] | None, bool]:
    """Choose the install's AI values from every zone's ORIGINAL values, in stable order.

    Returns ``(values, conflict)``: ``values`` is the stably-first zone with AI configured
    (``None`` when no zone has AI configured); ``conflict`` is True when another configured
    zone had different values (the occupant is told which zone's settings were kept).
    """
    configured = [original_ai_values(d) for d in entries_data]
    if normalize:
        # Compare every zone in one form: a zone migrated earlier holds its values already normalized.
        configured = [normalize(dict(v)) if v else v for v in configured]
    configured = [v for v in configured if was_ai_configured_v21(v)]
    if not configured:
        return None, False
    winner = configured[0]
    conflict = any(comparable_ai_values(v) != comparable_ai_values(winner) for v in configured[1:])
    return dict(winner), conflict


def unified_entry_data(
    data: Mapping[str, Any],
    install_values: Mapping[str, Any],
    normalize: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """This entry's data with the install's AI values; its own originals backed up when they differ.

    ``normalize`` puts the originals in the same form as ``install_values`` before comparing (the v21
    migration names the provider and maps "high" to "medium"), so a zone whose settings only changed form
    gets no backup, and no second copy of its key.
    """
    new_data = dict(data)
    own_original = original_ai_values(data)
    compared = normalize(dict(own_original)) if normalize else own_original
    if (
        comparable_ai_values(compared) != comparable_ai_values(install_values)
        and AI_SETTINGS_BACKUP_KEY not in new_data
    ):
        new_data[AI_SETTINGS_BACKUP_KEY] = own_original
    for key in V21_SHARED_KEYS:
        new_data.pop(key, None)
    new_data.update(install_values)
    return new_data


@callback
def async_copy_to_other_entries(hass: HomeAssistant, source_entry_id: str, values: Mapping[str, Any]) -> int:
    """Write the AI step's values to every other Climate Advisor entry. Returns how many changed.

    Values take effect on the next reload, like every other options section (Issue #573).
    """
    changed = 0
    shared = {key: values[key] for key in AI_SHARED_KEYS if key in values}
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.entry_id == source_entry_id:
            continue
        new_data = dict(entry.data)
        for key in AI_SHARED_KEYS:
            new_data.pop(key, None)
        new_data.update(shared)
        if new_data != dict(entry.data):
            hass.config_entries.async_update_entry(entry, data=new_data)
            changed += 1
    return changed
