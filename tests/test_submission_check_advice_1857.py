"""Issue #1857: the submission check asks a feature request for the right things.

- A free-form feature request is asked for the feature form's own parts, never for the bug form's (data or a
  hypothesis, versions); on round 2 only the feature parts still missing. A free-form bug report is asked for the bug
  form's parts.
- docs/scope-and-extensions.md says the runtime and savings entities and the official blueprints are planned.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import yaml

_ROOT = Path(__file__).resolve().parent.parent
_SCRIPT = _ROOT / ".github" / "scripts" / "submission_check.py"
_spec = importlib.util.spec_from_file_location("submission_check_1857", _SCRIPT)
sc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sc)

REPO = "gunkl/ClimateAdvisor"
BUG_WORDING = (
    "Please use the [bug or feature form](https://github.com/gunkl/ClimateAdvisor/issues/new/choose), or add its "
    "parts here: what the person at home experienced, what you expected, whether you have data (attach it) or a "
    "hypothesis, and your Climate Advisor and Home Assistant versions."
)
FEATURE_TITLE = "Feature: Support a dynamic tariff entity for energy cost estimation"
FEATURE_BODY = (
    "## Summary\n\n`energy_rate` is a single flat number entered by hand. That works for a flat tariff but not for "
    "households on a dynamic tariff.\n\n## Proposal\n\nAdd an optional entity selector for the price."
)


# ------------------------------------------------------------------------------------------------ about


# ------------------------------------------------------------------------------------------------ free-form requests


class TestFreeFormFeatureRequest:
    def test_feature_titles_are_recognised(self):
        for title in (
            FEATURE_TITLE,
            "feature request: something",
            "[Feature] something",
            "[Feature request] something",
            "Enhancement: something",
            "FEAT: something",
        ):
            assert sc.is_feature_request(title, [], {}), title
        for title in ("The fan is broken", "Featureless chart", "Heating stops after a feature change", ""):
            assert not sc.is_feature_request(title, [], {}), title
        assert sc.is_feature_request("Something", ["enhancement"], {})
        assert sc.is_feature_request("Something", [], {sc.F_TODAY: "by hand"})

    def test_round_1_gets_the_feature_wording_not_the_bug_wording(self):
        findings, labels = sc.check_issue(FEATURE_BODY, False, title=FEATURE_TITLE)
        assert labels == set() and len(findings) == 1 and findings[0]["level"] == "missing"
        text = findings[0]["text"]
        assert sc.FEATURE_FORM in text and "template=feature_request.yml" in text
        assert "what the person at home should get" in text and "how you handle it today" in text
        for bug_part in ("bug or feature form", "hypothesis", "versions", "attach", "experienced", "expected"):
            assert bug_part not in text, bug_part

    def test_the_enhancement_label_counts_too(self):
        findings, _ = sc.check_issue(FEATURE_BODY, False, title="Dynamic tariff", labels_now=["enhancement"])
        assert sc.FEATURE_FORM in findings[0]["text"]

    def test_the_feature_form_link_is_the_form_the_labels_come_from(self):
        form = yaml.safe_load((_ROOT / ".github/ISSUE_TEMPLATE/feature_request.yml").read_text(encoding="utf-8"))
        assert sc.FEATURE_FORM.endswith("issues/new?template=feature_request.yml")
        labels = [b["attributes"]["label"] for b in form["body"] if b["type"] != "markdown"]
        assert sc.F_OUTCOME in labels and sc.F_TODAY in labels

    def test_a_bug_gets_exactly_todays_wording(self):
        for title in ("The fan is broken", ""):
            findings, labels = sc.check_issue("The fan is broken", False, title=title)
            assert findings == [{"level": "missing", "text": BUG_WORDING}] and labels == set()
        # and called the old way
        assert sc.check_issue("The fan is broken", False)[0] == [{"level": "missing", "text": BUG_WORDING}]

    def test_round_2_is_not_asked_for_bug_parts(self):
        reply = "At home I'd like the cost to follow my Octopus price. Today I use a template by hand."
        findings, _ = sc.check_issue(FEATURE_BODY, True, comments=[reply], round_no=2, title=FEATURE_TITLE)
        assert findings == []

    def test_round_2_asks_only_for_the_feature_parts_still_missing(self):
        findings, _ = sc.check_issue(
            "Add an entity selector for the price.", True, comments=["See above."], round_no=2, title=FEATURE_TITLE
        )
        assert len(findings) == 1
        text = findings[0]["text"]
        assert "what the person at home should get" in text and "how you handle it today" in text
        for bug_part in ("version", "hypothesis", "expected", "experienced", "form"):
            assert bug_part not in text, bug_part
        findings, _ = sc.check_issue(
            "I want the cost to follow the price.", True, comments=["See above."], round_no=2, title=FEATURE_TITLE
        )
        assert len(findings) == 1 and "how you handle it today" in findings[0]["text"]
        assert "should get" not in findings[0]["text"]

    def test_a_bug_on_round_2_is_unchanged(self):
        reply = "Thanks. At home the house got cold overnight. I expected heat. Evidence: logs attached."
        findings, _ = sc.check_issue("The fan is broken", True, comments=[reply], round_no=2, title="Fan broken")
        assert findings == [
            {
                "level": "missing",
                "text": "Your update doesn't give your Climate Advisor version or your Home Assistant version yet. "
                "Adding it here is fine.",
            }
        ]

    def test_prepare_passes_the_title_and_labels(self, monkeypatch, tmp_path):
        import json

        issue = {
            "number": 1855,
            "state": "open",
            "title": FEATURE_TITLE,
            "body": FEATURE_BODY,
            "user": {"login": "r"},
            "labels": [],
        }
        monkeypatch.setattr(sc, "_gh", lambda *args: {"items": []} if "search/issues" in args else issue)
        monkeypatch.setattr(sc, "_gh_paginated", lambda path: [])
        for key, value in {"GH_REPO": REPO, "NUMBER": "1855", "TRIGGER": "opened", "OUT_DIR": str(tmp_path)}.items():
            monkeypatch.setenv(key, value)
        monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
        sc.cmd_prepare()
        check = json.loads((tmp_path / "check.json").read_text(encoding="utf-8"))
        assert len(check["findings"]) == 1 and sc.FEATURE_FORM in check["findings"][0]["text"]


# ------------------------------------------------------------------------------------------------ prompt and docs


def test_the_scope_page_marks_planned_work():
    page = (_ROOT / "docs" / "scope-and-extensions.md").read_text(encoding="utf-8")
    flat = " ".join(page.split())
    # costing: the runtime entities exist (#2066); the phase-out and runtime saved (#1564) are still planned
    costing = flat[flat.index("**Costing:**") : flat.index("**Device-specific code:**")]
    assert "**Today (#2066):**" in costing and "gas per therm or CCF" in costing
    assert "Energy Rate, Heating Power and Cooling Power" in costing and "utility meters" in costing
    assert "**Planned, not built yet:**" in costing and "(#1564)" in costing
    assert "These entities don't exist yet." not in flat
    assert "Climate Advisor publishes heating, cooling and fan runtime per day" not in flat
    # blueprints: planned, none shipped, examples in the docs
    assert "We ship and test a small official set" not in flat
    assert "None ship yet." in flat
    for doc in ("docs/configuration-options.md", "docs/room-radiator-valves.md", "docs/balancing-manual-registers.md"):
        assert doc in flat and (_ROOT / doc).is_file(), doc
    assert "Rooms that steer the thermostat" in (_ROOT / "docs/configuration-options.md").read_text(encoding="utf-8")
    assert "or the official blueprint, sets" not in flat
    # the dashboard companion and the library are direction, not done
    assert "**Direction: the dashboard becomes a companion**" in flat
    assert "There is no separate library yet." in flat
    # no blueprint ships in the repository, so the page must not say one does
    assert not list(_ROOT.glob("blueprints/**/*.yaml"))
    assert not list((_ROOT / "custom_components").glob("**/blueprints/**/*.yaml"))


def test_round_1_does_not_ask_a_clear_request_for_the_form():
    clear = (
        "I'd like the Analysis tab to show the real cost on my dynamic tariff. "
        "Today I enter an average price by hand, which is wrong on most days."
    )
    findings, _ = sc.check_issue(clear, False, title="Feature: dynamic tariff")
    assert findings == []


def test_round_1_asks_only_for_the_part_a_request_leaves_out():
    findings, _ = sc.check_issue("I'd like the cost to follow my live price.", False, title="Feature: live price")
    assert len(findings) == 1
    text = findings[0]["text"]
    assert "how you handle it today" in text.split("Please add", 1)[1]
    assert "what the person at home should get" not in text.split("Please add", 1)[1]
