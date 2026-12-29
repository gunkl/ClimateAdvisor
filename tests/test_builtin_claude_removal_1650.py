"""Issue #1650: built-in Claude is removed; the upgrade deletes its settings and keeps the occupant's AI running.

Occupant view: an install that used built-in Claude (an Anthropic API key pasted into Climate Advisor) keeps AI
switched on after the upgrade, now through a Home Assistant AI Task entity. The Claude key Climate Advisor stored is
deleted (everywhere, a backup copy included), the other Claude-only settings go with it, nothing else in the zone's
settings changes, and a Repairs notice asks the occupant to choose an AI Task entity. An install that did not use
built-in Claude gets no notice.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from custom_components.climate_advisor import async_migrate_entry
from custom_components.climate_advisor.const import (
    AI_RETIRED_KEYS,
    AI_SETTINGS_BACKUP_KEY,
    ISSUE_BUILTIN_CLAUDE_REMOVED,
)

_PKG = Path(__file__).resolve().parent.parent / "custom_components" / "climate_advisor"

_CLAUDE_ON = {
    "ai_enabled": True,
    "ai_provider": "builtin_claude",
    "ai_api_key": "sk-ant-secret-1",
    "ai_model": "claude-sonnet-5",
    "ai_reasoning_effort": "medium",
    "ai_max_tokens": 4096,
    "ai_temperature": 0.3,
    "ai_monthly_budget": 5,
    "ai_investigator_model": "claude-sonnet-4-6",
    "ai_investigator_reasoning_effort": "medium",
    "ai_investigator_max_tokens": 8192,
    "ai_auto_requests_per_day": 7,
    "ai_manual_requests_per_day": 11,
    "ai_investigator_enabled": True,
    "ai_investigator_requests_per_day": 4,
    "comfort_heat": 70,
    "wake_time": "06:30",
}


def _entry(entry_id: str, data: dict, version: int = 21):
    return SimpleNamespace(
        entry_id=entry_id, title=f"Zone {entry_id}", data=dict(data), version=version, unique_id=entry_id
    )


def _migrate(entries, *, order=None):
    """Run the real async_migrate_entry on every entry; returns the mock that records created Repairs issues."""
    hass = MagicMock()
    hass.config_entries.async_entries.return_value = entries

    def _update(entry, *, data, version, unique_id=None):
        entry.data = dict(data)
        entry.version = version

    hass.config_entries.async_update_entry.side_effect = _update
    with patch("custom_components.climate_advisor.ir.async_create_issue") as create:
        for e in order or entries:
            assert asyncio.run(async_migrate_entry(hass, e)) is True
    return create


class TestUpgradeFromBuiltInClaude:
    def test_ai_stays_on_with_the_ai_task_path_and_the_key_is_gone(self):
        e = _entry("a", _CLAUDE_ON)
        _migrate([e])
        assert e.version == 22
        assert e.data["ai_enabled"] is True
        assert e.data["ai_task_entity"] == ""  # Home Assistant's preferred AI Task entity
        for key in AI_RETIRED_KEYS:
            assert key not in e.data
        assert "sk-ant-secret-1" not in json.dumps(e.data)

    def test_every_other_setting_is_kept(self):
        e = _entry("a", _CLAUDE_ON)
        _migrate([e])
        assert e.data["ai_auto_requests_per_day"] == 7
        assert e.data["ai_manual_requests_per_day"] == 11
        assert e.data["ai_investigator_enabled"] is True
        assert e.data["ai_investigator_requests_per_day"] == 4
        assert e.data["comfort_heat"] == 70
        assert e.data["wake_time"] == "06:30"

    def test_a_persistent_repairs_notice_asks_for_an_entity(self, caplog):
        e = _entry("a", _CLAUDE_ON)
        with caplog.at_level(logging.WARNING):
            create = _migrate([e])
        args, kwargs = create.call_args
        assert args[2] == ISSUE_BUILTIN_CLAUDE_REMOVED == "builtin_claude_removed"
        assert kwargs["translation_key"] == "builtin_claude_removed"
        assert kwargs["is_persistent"] is True
        assert kwargs["is_fixable"] is False
        assert any("Built-in Claude was removed" in r.getMessage() for r in caplog.records)

    def test_the_key_is_not_logged(self, caplog):
        e = _entry("a", _CLAUDE_ON)
        with caplog.at_level(logging.DEBUG):
            _migrate([e])
        assert "sk-ant-secret-1" not in caplog.text

    def test_a_chosen_entity_is_not_overwritten(self):
        e = _entry("a", {**_CLAUDE_ON, "ai_task_entity": "ai_task.mine"})
        _migrate([e])
        assert e.data["ai_task_entity"] == "ai_task.mine"

    def test_enabled_without_a_key_was_not_running_so_ai_is_switched_off(self):
        e = _entry("a", {**_CLAUDE_ON, "ai_api_key": ""})
        create = _migrate([e])
        assert e.data["ai_enabled"] is False
        create.assert_not_called()


class TestUpgradeFromOtherSetups:
    def test_an_ai_task_install_loses_only_the_dead_keys_and_gets_no_notice(self):
        data = {
            "ai_enabled": True,
            "ai_provider": "ha_ai_task",
            "ai_task_entity": "ai_task.openai",
            "ai_model": "claude-sonnet-5",
            "ai_max_tokens": 4096,
            "ai_auto_requests_per_day": 5,
        }
        e = _entry("a", data)
        create = _migrate([e])
        assert e.data == {"ai_enabled": True, "ai_task_entity": "ai_task.openai", "ai_auto_requests_per_day": 5}
        create.assert_not_called()

    def test_ai_off_with_a_stored_key_loses_the_key_and_gets_no_notice(self):
        e = _entry("a", {**_CLAUDE_ON, "ai_enabled": False})
        create = _migrate([e])
        assert e.data["ai_enabled"] is False
        assert "ai_api_key" not in e.data
        create.assert_not_called()

    def test_an_entry_with_no_ai_settings_is_untouched(self):
        e = _entry("a", {"comfort_heat": 70})
        create = _migrate([e])
        assert e.data == {"comfort_heat": 70}
        assert e.version == 22
        create.assert_not_called()


class TestBackupCopyOfAZonesOwnSettings:
    def test_a_key_held_in_the_v21_backup_is_deleted_too(self):
        backup = {"ai_enabled": True, "ai_api_key": "sk-ant-secret-2", "ai_model": "m", "ai_task_entity": "ai_task.x"}
        e = _entry("a", {**_CLAUDE_ON, AI_SETTINGS_BACKUP_KEY: backup})
        _migrate([e])
        assert e.data[AI_SETTINGS_BACKUP_KEY] == {"ai_enabled": True, "ai_task_entity": "ai_task.x"}
        assert "sk-ant" not in json.dumps(e.data)

    def test_a_backup_left_empty_is_dropped(self):
        e = _entry("a", {**_CLAUDE_ON, AI_SETTINGS_BACKUP_KEY: {"ai_api_key": "sk-ant-secret-2"}})
        _migrate([e])
        assert AI_SETTINGS_BACKUP_KEY not in e.data

    def test_two_zones_with_different_keys_from_v20_end_with_no_key_anywhere(self):
        """The whole chain: v20 unifies (keeping the second zone's key in a backup), v22 then deletes both."""
        a = _entry("a", {**_CLAUDE_ON, "ai_api_key": "sk-ant-first"}, version=20)
        b = _entry("b", {**_CLAUDE_ON, "ai_api_key": "sk-ant-second"}, version=20)
        _migrate([a, b])
        for e in (a, b):
            assert e.version == 22
            assert "sk-ant" not in json.dumps(e.data)
            assert e.data["ai_enabled"] is True
            assert e.data["ai_task_entity"] == ""


class TestNothingReadsTheRetiredSettingsAnyMore:
    @pytest.mark.parametrize("key", AI_RETIRED_KEYS)
    def test_no_module_outside_the_migration_reads_a_retired_key(self, key):
        """A retired key appears only where the migrations read or delete it: const.py, __init__.py, the v21 helpers."""
        allowed = {"const.py", "__init__.py", "ai_settings_sync.py"}
        offenders = [
            path.name
            for path in _PKG.glob("*.py")
            if path.name not in allowed and f'"{key}"' in path.read_text(encoding="utf-8")
        ]
        assert offenders == []


class TestThePackageHasNoAiClientOfItsOwn:
    """Issue #2140: AI requests go only through Home Assistant's AI Task, and no name suggests otherwise."""

    def _offenders(self, pattern: str) -> list[str]:
        files = [p for suffix in ("py", "js", "html") for p in _PKG.rglob(f"*.{suffix}")]
        assert len(files) > 50  # the scan sees the package
        return [p.name for p in files if re.search(pattern, p.read_text(encoding="utf-8"))]

    def test_the_integration_installs_no_library(self):
        assert json.loads((_PKG / "manifest.json").read_text(encoding="utf-8"))["requirements"] == []

    def test_no_module_imports_or_calls_an_ai_provider(self):
        providers = r"api\.anthropic\.com|api\.openai\.com|generativelanguage\.googleapis\.com|openrouter\.ai/api"
        assert self._offenders(providers) == []
        assert self._offenders(r"(?m)^\s*(?:import|from)\s+(?:anthropic|openai|google\.genai|ollama)\b") == []

    def test_the_old_clients_names_are_gone(self):
        assert self._offenders(r"claude_api|claude_client|Claude(?:API|Client|Response)") == []


def _unified_issue_count(create) -> int:
    """How many distinct notices were raised (the issue id is fixed, so repeated creates are one card)."""
    return len(
        {
            (c.args[2], c.kwargs["translation_placeholders"]["zone"])
            for c in create.call_args_list
            if c.args[2] == "ai_settings_unified"
        }
    )


def _install_wide(e) -> tuple:
    return tuple(e.data.get(k) or "" for k in ("ai_enabled", "ai_task_entity", "ai_auto_requests_per_day"))


class TestSeveralZonesUpgradingOneAtATime:
    """Home Assistant migrates zone 1 through v21 and v22 before zone 2 starts; the order must not matter."""

    @pytest.mark.parametrize("version", [13, 20])
    @pytest.mark.parametrize("reverse", [False, True])
    def test_identical_zones_get_no_false_notice_and_no_needless_backup(self, version, reverse):
        a = _entry("a", {**_CLAUDE_ON, "climate_entity": "climate.a"}, version=version)
        b = _entry("b", {**_CLAUDE_ON, "climate_entity": "climate.b"}, version=version)
        create = _migrate([a, b], order=[b, a] if reverse else [a, b])
        assert _unified_issue_count(create) == 0
        for e in (a, b):
            assert e.version == 22 and AI_SETTINGS_BACKUP_KEY not in e.data
            assert "sk-ant" not in json.dumps(e.data)
        assert _install_wide(a) == _install_wide(b)

    @pytest.mark.parametrize("reverse", [False, True])
    def test_really_different_zones_get_exactly_one_notice_and_end_identical(self, reverse):
        a = _entry("a", {**_CLAUDE_ON, "ai_auto_requests_per_day": 2}, version=20)
        b = _entry("b", {**_CLAUDE_ON, "ai_auto_requests_per_day": 9}, version=20)
        create = _migrate([a, b], order=[b, a] if reverse else [a, b])
        assert _unified_issue_count(create) == 1
        assert _install_wide(a) == _install_wide(b)
        assert a.data["ai_auto_requests_per_day"] == 2  # the stably-first zone's settings win either way

    @pytest.mark.parametrize("reverse", [False, True])
    def test_a_claude_zone_and_a_zone_with_ai_off_agree_in_either_order(self, reverse):
        a = _entry("a", _CLAUDE_ON, version=20)
        b = _entry("b", {"ai_enabled": False, "comfort_heat": 70}, version=20)
        create = _migrate([a, b], order=[b, a] if reverse else [a, b])
        assert _unified_issue_count(create) == 0  # one zone had AI on: no disagreement to report
        assert _install_wide(a) == _install_wide(b)
        assert a.data["ai_enabled"] is True and b.data["ai_enabled"] is True
