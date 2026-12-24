"""Issue #1864: what Home Assistant's AI assistant may see of Climate Advisor, and keeping its help complete.

Occupant view: someone asks Home Assistant's assistant whether Climate Advisor is set up right, or what a setting
does. The assistant answers from ``llm.py``'s tools (tested on real Home Assistant in
``tests_ha/test_assistant_helper_1864.py``). This file checks their Home Assistant-free logic:

* **Redaction (owner decision 2026-12-09):** no setting whose key holds token, key, secret, password, latitude or
  longitude ever leaves as its value, at any depth, and no answer contains such a value anywhere.
* **Completeness (owner decision: CI fails until covered):** every setting is explainable (label, help text, a doc
  link into a section that exists); every repair notice the code creates and every setup warning or error is covered
  by ``check_setup`` or listed as excluded with a reason. A new one fails here until it is.
"""

from __future__ import annotations

import ast
import importlib
import json
import re
from pathlib import Path

import pytest

from custom_components.climate_advisor import assistant_helper as ah
from custom_components.climate_advisor.const import CONFIG_METADATA

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "custom_components" / "climate_advisor"
STRINGS = json.loads((PKG / "strings.json").read_text(encoding="utf-8"))
DOC = (ROOT / "docs" / "configuration-options.md").read_text(encoding="utf-8")


def _flatten(node: object, prefix: str, out: dict[str, str]) -> dict[str, str]:
    if isinstance(node, dict):
        for k, v in node.items():
            _flatten(v, f"{prefix}.{k}" if prefix else k, out)
    elif isinstance(node, str):
        out[prefix] = node
    return out


# Home Assistant's flat translation dict for this integration (English), as translation.async_get_translations gives
TEXTS = _flatten(STRINGS, "component.climate_advisor", {})


def _slug(heading: str) -> str:
    """GitHub's heading anchor: lower case, punctuation dropped, spaces to hyphens."""
    return re.sub(r"[^\w\- ]", "", heading.strip().lower()).replace(" ", "-")


DOC_SECTIONS = {_slug(m.group(1)) for m in re.finditer(r"^#{2,3} (.+)$", DOC, flags=re.M)}


# --------------------------------------------------------------------------------------------------------------------
# Redaction
# --------------------------------------------------------------------------------------------------------------------

SECRET_KEYS = (
    "github_token",
    "ai_api_key",
    "api_key",
    "client_secret",
    "password",
    "latitude",
    "longitude",
    "home_latitude",
    "notify_service",
)


@pytest.mark.parametrize("key", SECRET_KEYS)
def test_a_secret_setting_is_only_ever_set_or_not_set(key):
    assert ah.is_secret_setting(key)
    assert ah.shown_value(key, "s3cr3t-value-1864") == "configured"
    assert ah.shown_value(key, 52.1234) == "configured"
    assert ah.shown_value(key, "") == "not set" and ah.shown_value(key, None) == "not set"


def test_every_setting_key_with_a_secret_word_is_redacted():
    """Every key Climate Advisor knows (forms and CONFIG_METADATA) that names a secret is redacted."""
    words = ("token", "key", "secret", "password", "latitude", "longitude")
    for key in ah.all_setting_keys(TEXTS):
        if any(w in key.lower() for w in words):
            assert ah.is_secret_setting(key), key


def test_ordinary_settings_are_shown_as_they_are():
    assert not ah.is_secret_setting("comfort_heat")
    assert ah.shown_value("comfort_heat", 70.0) == 70.0
    assert ah.shown_value("door_window_sensors", ("binary_sensor.a",)) == ["binary_sensor.a"]


def test_redaction_reaches_nested_values_and_scrub_removes_secret_text_anywhere():
    config = {
        "comfort_heat": 70,
        "github_token": "ghp_abcdefghijklmnop",
        "rooms": [{"name": "Den", "api_key": "room-secret-123"}],
        "latitude": 37.7749,
    }
    shown = ah.redact(config)
    assert shown["github_token"] == "configured" and shown["latitude"] == "configured"
    assert shown["rooms"] == [{"name": "Den", "api_key": "configured"}]
    secrets = ah.secret_strings(config)
    assert {"ghp_abcdefghijklmnop", "room-secret-123", "37.7749"} <= secrets
    payload = {"text": "token ghp_abcdefghijklmnop and room-secret-123 at 37.7749", "n": [{"x": "37.7749!"}]}
    out = ah.scrub(payload, secrets)
    assert json.dumps(out).count("[redacted]") == 4
    for secret in secrets:
        assert secret not in json.dumps(out)
    assert ah.scrub(payload, []) is payload


def test_scrub_can_use_stand_ins_and_whole_words():
    names = {"Den": "room_1", "Den nap": "period_1"}
    assert ah.scrub(["Den nap in Den, Denver", {"Den": 1}], names, whole_words=True) == [
        "period_1 in room_1, Denver",
        {"room_1": 1},
    ]


def test_explain_setting_never_returns_a_secret_value():
    config = {key: f"value-{key}-1864" for key in SECRET_KEYS}
    config["temp_unit"] = "fahrenheit"
    for key in (*SECRET_KEYS, "github_token", "github_repo"):
        out = ah.explain_setting(key, TEXTS, config)
        text = json.dumps(out)
        for secret_key in SECRET_KEYS:
            assert f"value-{secret_key}-1864" not in text, (key, secret_key)


def test_json_value_handles_stored_types():
    from datetime import date, datetime, time

    assert ah.json_value(time(6, 30)) == "06:30:00"
    assert ah.json_value(date(2026, 12, 9)) == "2026-12-09"
    assert ah.json_value(datetime(2026, 12, 9, 1, 2)) == "2026-12-09T01:02:00"
    assert ah.json_value({1: {2, 3}}) == {"1": [2, 3]}
    assert ah.json_value(object()).startswith("<object")


# --------------------------------------------------------------------------------------------------------------------
# Settings: every one explainable
# --------------------------------------------------------------------------------------------------------------------


def test_every_form_field_and_metadata_key_is_explainable():
    fields = ah.form_fields(TEXTS)
    keys = ah.all_setting_keys(TEXTS)
    assert set(CONFIG_METADATA) - set(ah.SETTING_EXCLUSIONS) <= set(keys)
    assert set(fields) - set(ah.SETTING_EXCLUSIONS) <= set(keys)
    for key in keys:
        out = ah.explain_setting(key, TEXTS, {})
        assert out["label"] and out["label"] != key or key in CONFIG_METADATA, key
        assert out.get("help") or out.get("explanation"), f"{key}: no help text and no explanation"
        anchor = out["doc"].partition("#")[2]
        assert anchor in DOC_SECTIONS, f"{key}: doc section #{anchor} is not in docs/configuration-options.md"
    for key, field_list in fields.items():
        for field in field_list:
            assert field.help, f"{field.where}.{key}: no help text (data_description)"


def test_every_form_step_and_category_has_a_doc_section():
    steps = {
        f"{flow}.{step}"
        for flow in ("config", "options")
        for step, body in STRINGS[flow]["step"].items()
        if body.get("data")
    }
    assert steps <= set(ah.STEP_DOC_SECTIONS), sorted(steps - set(ah.STEP_DOC_SECTIONS))
    assert set(ah.STEP_DOC_SECTIONS.values()) <= DOC_SECTIONS
    categories = {meta.get("category") for meta in CONFIG_METADATA.values()}
    assert categories <= set(ah.CATEGORY_DOC_SECTIONS), categories - set(ah.CATEGORY_DOC_SECTIONS)
    assert set(ah.CATEGORY_DOC_SECTIONS.values()) <= DOC_SECTIONS


def test_explain_setting_gives_value_default_unit_and_where():
    config = {"comfort_heat": 68.0, "temp_unit": "celsius"}
    out = ah.explain_setting("comfort_heat", TEXTS, config)
    assert out["label"] == STRINGS["options"]["step"]["setpoints"]["data"]["comfort_heat"]
    assert out["current_value"] == 20.0 and out["current_unit"] == "celsius"
    assert out["default_unit"] == "celsius"
    assert "Temperature Setpoints" in out["where_to_change"]
    assert out["doc"] == f"{ah.DOCS_URL}#temperature-setpoints"
    unset = ah.explain_setting("comfort_cool", TEXTS, {})
    assert unset["current_value_note"] == "not set, so the default applies"
    assert ah.explain_setting("climate_entity", TEXTS, {})["current_value"] == "not set"
    assert ah.explain_setting("zone_name", TEXTS, {}, title="Upstairs")["current_value"] == "Upstairs"
    minutes = [k for k, m in CONFIG_METADATA.items() if m.get("display_transform") == "seconds_to_minutes"][0]
    assert ah.explain_setting(minutes, TEXTS, {minutes: 600})["current_unit"] == "minutes"
    delta = ah.explain_setting("comfort_deadband_hot_f", TEXTS, {"comfort_deadband_hot_f": 9.0, "temp_unit": "celsius"})
    assert delta["current_value"] == 5.0 and delta["current_unit"] == "celsius"


def test_where_to_change_and_doc_link_fall_back():
    assert ah.where_to_change([], TEXTS) == "The Settings tab of the Climate Advisor dashboard"
    setup_only = [ah.FieldText("config.user", "x", "y")]
    assert "Reconfigure" in ah.where_to_change(setup_only, TEXTS)
    sub_step = [ah.FieldText("options.rooms_add", "x", "y")]
    assert ah.where_to_change(sub_step, TEXTS).endswith("> Rooms")
    assert ah.doc_link("not_a_setting", []) == ah.DOCS_URL
    assert ah.doc_link("comfort_heat", []).endswith("#temperature-setpoints")


def test_find_and_list_settings():
    label = STRINGS["options"]["step"]["setpoints"]["data"]["setback_heat"]
    assert ah.find_setting(label.upper(), TEXTS) == "setback_heat"
    assert ah.find_setting("  COMFORT_HEAT ", TEXTS) == "comfort_heat"
    assert ah.find_setting("comfort_heat", TEXTS) == "comfort_heat"
    assert ah.find_setting("no such thing", TEXTS) is None
    listed = ah.list_settings(TEXTS)
    assert {"setting": "setback_heat", "label": label} in listed
    assert len(listed) == len(ah.all_setting_keys(TEXTS))


def test_form_fields_ignores_other_translations():
    texts = {"component.other.options.step.x.data.y": "Y", "component.climate_advisor.options.step.x.title": "T"}
    assert ah.form_fields(texts) == {}


# --------------------------------------------------------------------------------------------------------------------
# Repair notices and setup warnings: covered by check_setup, or excluded with a reason
# --------------------------------------------------------------------------------------------------------------------


def _created_issue_keys() -> set[str]:
    """Every translation_key passed to ``ir.async_create_issue`` anywhere in the package (literal or const name)."""
    const = importlib.import_module("custom_components.climate_advisor.const")
    keys: set[str] = set()
    for path in PKG.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not (isinstance(node, ast.Call) and getattr(node.func, "attr", None) == "async_create_issue"):
                continue
            for kw in node.keywords:
                if kw.arg != "translation_key":
                    continue
                for sub in ast.walk(kw.value):
                    if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                        keys.add(sub.value)
                    elif isinstance(sub, ast.Name) and isinstance(getattr(const, sub.id, None), str):
                        keys.add(getattr(const, sub.id))
    return keys


def test_every_repair_notice_is_covered_or_excluded_with_a_reason():
    created = _created_issue_keys()
    assert {"weather_no_forecast", "thermostat_recalibration", "reload_needed"} <= created  # the scan works
    known = created | set(STRINGS["issues"])
    covered, excluded = set(ah.REPAIR_COVERAGE), set(ah.REPAIR_EXCLUSIONS)
    assert not covered & excluded
    missing = known - covered - excluded
    assert not missing, f"repair notices check_setup neither covers nor excludes (with a reason): {sorted(missing)}"
    assert not (covered | excluded) - known, "stale entries"
    assert all(reason.strip() for reason in [*ah.REPAIR_COVERAGE.values(), *ah.REPAIR_EXCLUSIONS.values()])


def test_every_covered_repair_notice_says_what_to_do():
    for key in ah.REPAIR_COVERAGE:
        issue = STRINGS["issues"][key]
        text = issue.get("description") or issue["fix_flow"]["step"]["init"].get("description")
        assert text and len(text) > 40, key


def test_every_setup_warning_and_error_is_covered_or_excluded_with_a_reason():
    known = set(STRINGS["config"].get("error", {})) | set(STRINGS["options"].get("error", {}))
    covered, excluded = set(ah.SETUP_WARNING_COVERAGE), set(ah.SETUP_WARNING_EXCLUSIONS)
    assert not covered & excluded
    missing = known - covered - excluded
    assert not missing, f"setup warnings check_setup neither covers nor excludes (with a reason): {sorted(missing)}"
    assert not (covered | excluded) - known, "stale entries"
    assert all(r.strip() for r in [*ah.SETUP_WARNING_COVERAGE.values(), *ah.SETUP_WARNING_EXCLUSIONS.values()])
    # every warning (a key ending in _warning) can be found on a saved zone: none is excluded
    assert not {k for k in excluded if k.endswith("_warning")}


def test_warning_advice_drops_the_form_only_words():
    errors = STRINGS["options"]["error"]
    assert ah.warning_advice(errors["vacation_freeze_warning"]).endswith("Pipes can freeze during a long trip.")
    assert ah.warning_advice(errors["whf_command_only_warning"]).endswith(
        "To change it, add a fan state sensor in Sensors & Fan options."
    )
    for key in ah.SETUP_WARNING_COVERAGE:
        assert "Submit again" not in ah.warning_advice(errors.get(key) or STRINGS["config"]["error"][key]), key
    assert ah.warning_advice("plain") == "plain"


def test_entity_problem_says_what_to_do():
    gone = ah.entity_problem("weather_entity", "weather.x", "weather service", "critical", "missing")
    assert gone["kind"] == "entity" and "does not exist" in gone["problem"] and gone["what_to_do"]
    down = ah.entity_problem("weather_entity", "weather.x", "weather service", "critical", "unavailable")
    assert "unavailable" in down["problem"] and down["importance"] == "critical"


# --------------------------------------------------------------------------------------------------------------------
# Process: PR template, submission check, claude.md and the scope page ask for it
# --------------------------------------------------------------------------------------------------------------------


def test_pr_template_asks_how_the_assistant_helper_covers_the_change():
    template = (ROOT / ".github" / "pull_request_template.md").read_text(encoding="utf-8")
    assert "Assistant helper" in template and "check_setup" in template and "explain_setting" in template


def test_rule_is_written_down():
    assert "assistant_helper" in (ROOT / "claude.md").read_text(encoding="utf-8")
    assert "check_setup" in (ROOT / "docs" / "scope-and-extensions.md").read_text(encoding="utf-8")
