"""The nightly docs refresh runs only when a release is published that the docs don't cover yet."""

from __future__ import annotations

import importlib.util
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parent.parent / ".github" / "scripts" / "docs_refresh_check.py"
_spec = importlib.util.spec_from_file_location("docs_refresh_check", _SCRIPT)
drc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(drc)


def _rel(tag, published="2026-12-10T00:00:00Z", draft=False, prerelease=False):
    return {"tag_name": tag, "published_at": published, "draft": draft, "prerelease": prerelease}


RELEASES = [
    _rel("v1.0.58", "2026-12-18T00:00:00Z", prerelease=True),
    _rel("v1.0.54", "2026-12-15T00:00:00Z"),
    _rel("v1.0.38", "2026-12-01T00:00:00Z"),
]


def test_new_pre_release_runs():
    r = drc.decide(RELEASES, "v1.0.54", set())
    assert r["should_run"] and r["tag"] == "v1.0.58" and r["previous"] == "v1.0.54"


def test_already_covered_does_nothing():
    assert not drc.decide(RELEASES, "v1.0.58", set())["should_run"]


def test_open_refresh_pr_does_nothing():
    assert not drc.decide(RELEASES, "v1.0.54", {"docs/refresh-v1.0.58"})["should_run"]


def test_drafts_and_unpublished_are_ignored():
    rels = [_rel("v1.0.60", draft=True), {"tag_name": "v1.0.59", "published_at": None}, *RELEASES]
    assert drc.decide(rels, "v1.0.58", set())["should_run"] is False


def test_newest_by_date_not_list_order():
    rels = [RELEASES[2], RELEASES[0], RELEASES[1]]
    assert drc.decide(rels, "v1.0.54", set())["tag"] == "v1.0.58"


def test_no_releases():
    assert drc.decide([], None, set()) == {
        "should_run": False,
        "tag": "",
        "previous": "",
        "reason": "no published release",
    }


def test_forced_tag_always_runs():
    r = drc.decide(RELEASES, "v1.0.58", {"docs/refresh-v1.0.58"}, force_tag="v1.0.58")
    assert r["should_run"] and r["tag"] == "v1.0.58"


def test_marker_names_a_real_tag_format():
    import json

    marker = json.loads((Path(__file__).resolve().parent.parent / "docs" / "docs-refresh.json").read_text())
    assert marker["covered_release"].startswith("v")


def test_workflow_regenerates_all_screenshots_auto_merges_and_files_issues():
    wf = (Path(__file__).resolve().parent.parent / ".github" / "workflows" / "docs-refresh.yml").read_text()
    assert "tools/docs_screenshots/payloads.py" in wf and "tools/docs_screenshots/shoot.cjs" in wf
    assert "tools/docs_screenshots/assistant_demo.py" in wf and "tools/docs_screenshots/assistant_demo.cjs" in wf
    assert "gh pr merge" in wf and "--auto" in wf  # owner rule 2026-12-18: merges itself once CI passes
    assert "gh issue create" in wf and "Bash(gh issue create:*)" in wf  # failures and attention items become issues
    assert "issues: write" in wf
