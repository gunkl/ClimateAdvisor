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
    # the assistant demo GIF is the owner's to render (owner rule, 2026-12-19): no workflow step renders it
    assert "assistant_demo.py" not in wf and "assistant_demo.cjs" not in wf and "ffmpeg" not in wf
    assert "refresh_merge.sh docs" in wf  # owner rule 2026-12-18: merges itself once CI passes
    assert "gh issue create" in wf and "Bash(gh issue create:*)" in wf  # failures and attention items become issues
    assert "issues: write" in wf


# Issue #1943: the assistant helper refresh runs the same check on its own marker and branches.


def test_default_arguments_keep_the_docs_refresh():
    args = drc.parse_args([])
    assert args.marker == Path("docs/docs-refresh.json") and args.branch_prefix == "docs/refresh-"


def test_branch_prefix_decides_which_open_pr_counts():
    assistant = "assistant/refresh-"
    assert not drc.decide(RELEASES, "v1.0.54", {"assistant/refresh-v1.0.58"}, branch_prefix=assistant)["should_run"]
    # the docs refresh PR for the same release does not stop the assistant refresh, nor the other way round
    assert drc.decide(RELEASES, "v1.0.54", {"docs/refresh-v1.0.58"}, branch_prefix=assistant)["should_run"]
    assert drc.decide(RELEASES, "v1.0.54", {"assistant/refresh-v1.0.58"})["should_run"]


def test_main_reads_the_marker_it_is_given(tmp_path, monkeypatch, capsys):
    marker = tmp_path / "assistant-refresh.json"
    marker.write_text('{"covered_release": "v1.0.58"}', encoding="utf-8")
    calls = []

    def fake_gh(path):
        calls.append(path)
        return RELEASES if "releases" in path else [{"head": {"ref": "assistant/refresh-v1.0.58"}}]

    monkeypatch.setattr(drc, "_gh_json", fake_gh)
    monkeypatch.setenv("GH_REPO", "owner/repo")
    monkeypatch.delenv("FORCE_TAG", raising=False)
    out_file = tmp_path / "out.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out_file))
    assert drc.main(["--marker", str(marker), "--branch-prefix", "assistant/refresh-"]) == 0
    assert "should_run=false\ntag=v1.0.58\nprevious=v1.0.58" in out_file.read_text(encoding="utf-8")
    marker.write_text('{"covered_release": "v1.0.54"}', encoding="utf-8")
    drc.main(["--marker", str(marker), "--branch-prefix", "assistant/refresh-"])  # its PR is open: still no run
    assert out_file.read_text(encoding="utf-8").count("should_run=false") == 2
    drc.main(["--marker", str(marker)])  # the docs prefix: that open PR is not a docs refresh PR
    assert "should_run=true\ntag=v1.0.58\nprevious=v1.0.54" in out_file.read_text(encoding="utf-8")
    assert "reason:" in capsys.readouterr().out


def test_assistant_marker_names_a_real_tag_format():
    import json

    marker = json.loads((Path(__file__).resolve().parent.parent / "docs" / "assistant-refresh.json").read_text())
    assert marker["covered_release"].startswith("v")


def _workflow() -> dict:
    import yaml

    return yaml.safe_load((Path(__file__).resolve().parent.parent / ".github/workflows/docs-refresh.yml").read_text())


def _step(job: dict, needle: str) -> dict:
    return next(s for s in job["steps"] if needle in s.get("name", ""))


def test_assistant_job_runs_after_the_docs_job_whatever_it_did():
    wf = _workflow()
    job = wf["jobs"]["assistant"]
    assert job["needs"] == "refresh"
    assert "!cancelled()" in job["if"]  # runs when the docs job was skipped or failed
    assert wf["concurrency"]["group"] == "docs-refresh"  # one workflow: one queue with the docs job
    check = _step(job, "doesn't cover yet")["run"]
    assert "--marker docs/assistant-refresh.json" in check and "--branch-prefix assistant/refresh-" in check


def test_assistant_job_copies_the_docs_job_patterns():
    wf = _workflow()
    docs, job = wf["jobs"]["refresh"], wf["jobs"]["assistant"]
    action = next(s for s in docs["steps"] if "claude-code-action" in s.get("uses", ""))
    agent = next(s for s in job["steps"] if "claude-code-action" in s.get("uses", ""))
    assert agent["uses"] == action["uses"]  # the same pinned SHA
    for key in ("anthropic_federation_rule_id", "anthropic_organization_id", "anthropic_service_account_id"):
        assert agent["with"][key] == action["with"][key]
    assert job["permissions"] == docs["permissions"]
    prompt = agent["with"]["prompt"]
    for needle in ("assistant/refresh-", "coverage.md", "add_fix_entry.py", "open-issues.txt"):
        assert needle in prompt, needle
    # the README demo's content is the owner's (2026-12-19): the job neither reads nor judges it
    assert "assistant_demo" not in prompt and "never judge its content" in prompt
    assert "assistant_demo" not in _step(job, "Gather")["run"]
    # no AI as a contributor (claude.md, 2026-12-22): no Co-Authored-By or AI author; same git identity as the docs job
    assert (
        "NO AI as a contributor" in prompt and "Co-Authored-By" in prompt and "${{ steps.check.outputs.tag }}" in prompt
    )
    assert agent["with"]["bot_name"] == action["with"]["bot_name"] == "github-actions[bot]"
    gather = _step(job, "Gather")["run"]
    assert "tools/assistant_coverage.py" in gather and "git diff --stat" in gather and "CHANGELOG.md" in gather
    assert _step(job, "fails")["if"] == "${{ failure() }}"
    assert "gh issue create" in _step(job, "fails")["run"]


def test_merge_decisions_run_apart_from_the_agents():
    jobs = _workflow()["jobs"]
    for kind, agent_job in (("docs", "refresh"), ("assistant", "assistant")):
        job = jobs[f"{kind}-merge"]
        assert job["needs"] == agent_job
        # the agent job succeeded; a failed or skipped docs job must not hold back the assistant's merge
        assert f"!cancelled() && needs.{agent_job}.result == 'success'" in job["if"]
        assert "id-token" not in job["permissions"] and not any("claude" in s.get("uses", "") for s in job["steps"])
        checkout = job["steps"][0]["with"]
        assert checkout["ref"] == "main" and checkout["persist-credentials"] is False
        assert _step(job, "auto-merge")["run"] == f'.github/scripts/refresh_merge.sh {kind} "$TAG"'
        assert _step(job, "fails")["if"] == "${{ failure() }}"
        # the tag comes from the check step, which runs before the agent
        outputs = jobs[agent_job]["outputs"]
        assert set(outputs.values()) == {"${{ steps.check.outputs.should_run }}", "${{ steps.check.outputs.tag }}"}
        steps = jobs[agent_job]["steps"]
        agent = next(i for i, s in enumerate(steps) if "claude-code-action" in s.get("uses", ""))
        assert next(i for i, s in enumerate(steps) if s.get("id") == "check") < agent
        assert not any("gh pr merge" in s.get("run", "") or "refresh_merge" in s.get("run", "") for s in steps)


def test_agents_see_only_issues_by_the_owner_and_the_bots():
    jobs = _workflow()["jobs"]
    for name in ("refresh", "assistant"):
        steps = jobs[name]["steps"]
        listing = _step(jobs[name], "List the open refresh issues")
        agent = next(s for s in steps if "claude-code-action" in s.get("uses", ""))
        assert steps.index(listing) == steps.index(agent) - 1
        assert 'select(.pull_request == null and (.user.login | IN(env.OWNER, "github-actions[bot]"' in listing["run"]
        assert listing["env"]["OWNER"] == "${{ github.repository_owner }}"
        tools, prompt = agent["with"]["claude_args"], agent["with"]["prompt"]
        for reader in ("gh issue list", "gh issue view", "gh pr view", "gh pr list", "gh api"):
            assert reader not in tools and reader not in prompt, reader
        assert "git log" not in prompt
        assert "open-issues.txt" in prompt
