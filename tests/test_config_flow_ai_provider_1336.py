"""Issue #1336: the AI settings options step picks a Home Assistant AI Task entity, once for the whole install.

Occupant story: the owner opens AI settings in any zone, picks a Home Assistant AI Task entity (no key is asked
for; built-in Claude is gone, Issue #1650) and the daily request limits, and saves. Every zone gets the same AI
settings. When the chosen
provider's limits are known to be too small for a full report, a warning step says which setting to raise, but
the save has already happened and is never blocked.

These drive the REAL options-flow step handlers (``_make_options_flow``), never a re-implementation.
"""

from __future__ import annotations

import asyncio
import sys
import types
from unittest.mock import AsyncMock, patch

import pytest

from tests.test_config_flow import _make_config_entry, _make_options_flow

_AI_LIMITS = "custom_components.climate_advisor.ai_limits"


def _submit(**overrides):
    values = {
        "ai_enabled": True,
        "ai_auto_requests_per_day": 5,
        "ai_manual_requests_per_day": 20,
        "ai_investigator_enabled": True,
        "ai_investigator_requests_per_day": 3,
    }
    values.update(overrides)
    return values


@pytest.fixture
def limits(monkeypatch):
    """Install a stub ``ai_limits`` reader (BE builds the real one); returns the AsyncMock to configure."""
    import custom_components.climate_advisor as pkg

    reader = AsyncMock(return_value={"readable": True, "checks": [], "ok": True})
    stub = types.ModuleType(_AI_LIMITS)
    stub.async_read_limits = reader
    monkeypatch.setitem(sys.modules, _AI_LIMITS, stub)
    monkeypatch.setattr(pkg, "ai_limits", stub, raising=False)
    return reader


def _run(flow, user_input):
    return asyncio.run(flow.async_step_ai_settings(user_input))


class TestVersion:
    def test_config_entry_version_is_22(self):
        from custom_components.climate_advisor.config_flow import ClimateAdvisorConfigFlow

        assert ClimateAdvisorConfigFlow.VERSION == 22


class TestForm:
    def test_the_form_offers_exactly_the_ai_task_entity_and_the_request_limits(self):
        from homeassistant.helpers import selector

        flow, _ = _make_options_flow({"ai_task_entity": "ai_task.claude"})
        selector.EntitySelectorConfig.reset_mock()
        result = _run(flow, None)

        assert result["step_id"] == "ai_settings"
        keys = {str(k): k for k in result["data_schema"].schema}
        assert set(keys) == {
            "ai_enabled",
            "ai_backend",
            "ai_task_entity",
            "ai_endpoint_url",
            "ai_endpoint_model",
            "ai_endpoint_api_key",
            "ai_endpoint_max_tokens",
            "ai_auto_requests_per_day",
            "ai_manual_requests_per_day",
            "ai_investigator_enabled",
            "ai_investigator_requests_per_day",
        }
        assert keys["ai_task_entity"].description == {"suggested_value": "ai_task.claude"}
        assert selector.EntitySelectorConfig.call_args.kwargs["filter"]["domain"] == "ai_task"

    def test_entity_picker_filters_on_generate_data_when_ai_task_is_loaded(self, monkeypatch):
        """Same filter as HA's ai_task/services.yaml; without ai_task loaded, every ai_task entity is offered."""
        from homeassistant.helpers import selector

        from custom_components.climate_advisor import config_flow

        monkeypatch.delitem(sys.modules, "homeassistant.components.ai_task", raising=False)
        selector.EntitySelectorConfig.reset_mock()
        config_flow._ai_task_entity_selector()
        assert selector.EntitySelectorConfig.call_args.kwargs == {"filter": {"domain": "ai_task"}}

        monkeypatch.setitem(sys.modules, "homeassistant.components.ai_task", types.ModuleType("ai_task"))
        selector.EntitySelectorConfig.reset_mock()
        config_flow._ai_task_entity_selector()
        assert selector.EntitySelectorConfig.call_args.kwargs == {
            "filter": {"domain": "ai_task", "supported_features": ["ai_task.AITaskEntityFeature.GENERATE_DATA"]}
        }


class TestSaving:
    def test_no_key_is_asked_for(self, limits):
        flow, _ = _make_options_flow({})
        result = _run(flow, _submit())
        assert result["type"] == "menu"
        data = flow.config_entry.data
        assert data["ai_task_entity"] == ""  # an empty picker means HA's preferred AI Task entity
        assert "ai_api_key" not in data and "ai_provider" not in data

    def test_ai_task_entity_is_saved(self, limits):
        flow, _ = _make_options_flow({})
        _run(flow, _submit(ai_task_entity="ai_task.anthropic"))
        assert flow.config_entry.data["ai_task_entity"] == "ai_task.anthropic"

    def test_number_fields_are_stored_as_integers(self, limits):
        flow, _ = _make_options_flow({})
        _run(flow, _submit(ai_auto_requests_per_day=6.0, ai_manual_requests_per_day=9.0))
        data = flow.config_entry.data
        assert data["ai_auto_requests_per_day"] == 6 and isinstance(data["ai_auto_requests_per_day"], int)
        assert data["ai_manual_requests_per_day"] == 9 and isinstance(data["ai_manual_requests_per_day"], int)


class TestInstallWide:
    def test_saving_copies_ai_settings_to_every_other_zone(self, limits):
        flow, _ = _make_options_flow({"climate_entity": "climate.a", "ai_enabled": False})
        flow.config_entry.entry_id = "zone_a"
        other = _make_config_entry({"climate_entity": "climate.b", "ai_enabled": False, "ai_task_entity": "old"})
        other.entry_id = "zone_b"
        flow.hass.config_entries.async_entries.return_value = [flow.config_entry, other]

        _run(flow, _submit(ai_task_entity="ai_task.anthropic"))

        assert other.data["climate_entity"] == "climate.b"  # the zone's own settings stay
        from custom_components.climate_advisor.ai_settings_sync import extract_ai_values

        assert extract_ai_values(other.data) == extract_ai_values(flow.config_entry.data)
        assert other.data["ai_task_entity"] == "ai_task.anthropic"


class TestLimitWarning:
    def test_small_limits_show_the_warning_after_saving(self, limits):
        limits.return_value = {
            "entity_id": "ai_task.anthropic",
            "integration": "anthropic",
            "readable": True,
            "checks": [
                {"kind": "output", "setting": "max_tokens", "value": 3000, "required": 8192, "ok": False},
                {"kind": "context", "setting": "num_ctx", "value": 20000, "required": 16384, "ok": True},
            ],
            "ok": False,
        }
        flow, _ = _make_options_flow({})
        texts = {"ai_limit_output": "{integration}: the output limit ({setting}) is {value} tokens; needs {required}."}
        with patch(
            "custom_components.climate_advisor.config_flow._async_texts", new_callable=AsyncMock, return_value=texts
        ):
            result = _run(flow, _submit(ai_task_entity="ai_task.anthropic"))

        assert flow.config_entry.data["ai_task_entity"] == "ai_task.anthropic"  # saved before the warning
        assert result["type"] == "form" and result["step_id"] == "ai_limits_warning"
        assert result["description_placeholders"]["checks"] == (
            "- anthropic: the output limit (max_tokens) is 3000 tokens; needs 8192."
        )
        assert dict(limits.call_args.args[1])["ai_task_entity"] == "ai_task.anthropic"
        # Submitting the warning goes back to the menu, the same as every other section.
        after = asyncio.run(flow.async_step_ai_limits_warning({}))
        assert after["type"] == "menu"

    def test_good_or_unreadable_limits_go_straight_to_the_menu(self, limits):
        for answer in (
            {"readable": True, "checks": [], "ok": True},
            {"readable": False, "checks": [], "ok": True},
        ):
            limits.return_value = answer
            flow, _ = _make_options_flow({})
            assert _run(flow, _submit())["type"] == "menu"

    def test_a_failing_reader_never_blocks_saving(self, limits):
        limits.side_effect = RuntimeError("boom")
        flow, _ = _make_options_flow({})
        result = _run(flow, _submit())
        assert result["type"] == "menu"
        assert flow.config_entry.data["ai_enabled"] is True

    def test_missing_reader_module_never_blocks_saving(self, monkeypatch):
        import custom_components.climate_advisor as pkg

        monkeypatch.setitem(sys.modules, _AI_LIMITS, None)  # import raises ImportError
        monkeypatch.delattr(pkg, "ai_limits", raising=False)
        flow, _ = _make_options_flow({})
        result = _run(flow, _submit())
        assert result["type"] == "menu"
        assert flow.config_entry.data["ai_enabled"] is True

    def test_no_check_when_ai_is_off(self, limits):
        flow, _ = _make_options_flow({})
        _run(flow, _submit(ai_enabled=False))
        limits.assert_not_called()


class TestNewZoneJoinsInstallAiSettings:
    """A zone added later starts with the install's AI settings (they are install-wide)."""

    def _create(self, existing_data):
        from tests.test_config_flow import _make_config_flow

        flow = _make_config_flow()
        existing = []
        if existing_data is not None:
            entry = _make_config_entry(existing_data)
            existing = [entry]
        flow.hass.config_entries.async_entries = lambda domain=None: existing
        return asyncio.run(
            flow.async_step_schedule(
                {"zone_name": "Z2", "wake_time": "07:00:00", "sleep_time": "23:00:00", "briefing_time": "06:30:00"}
            )
        )

    def test_new_zone_copies_ai_values_from_existing_zone(self):
        result = self._create(
            {
                "climate_entity": "climate.a",
                "ai_enabled": True,
                "ai_task_entity": "ai_task.openai",
                "ai_manual_requests_per_day": 7,
            }
        )
        data = result["data"]
        assert data["ai_enabled"] is True
        assert data["ai_task_entity"] == "ai_task.openai"
        assert data["ai_manual_requests_per_day"] == 7
        assert "climate_entity" not in data or data["climate_entity"] != "climate.a"

    def test_first_zone_gets_no_ai_values(self):
        result = self._create(None)
        assert "ai_task_entity" not in result["data"]
