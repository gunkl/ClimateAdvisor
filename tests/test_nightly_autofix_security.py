"""Security tests for .github/workflows/nightly-autofix.yml.

Verifies that the nightly auto-diagnosis workflow only passes trusted-author issue
content to the agent, refuses issues opened by untrusted users, ignores third-party
comments when extracting nightly-run IDs, and restricts gh tool permissions.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

_ROOT = Path(__file__).resolve().parent.parent
_AUTOFIX = yaml.safe_load((_ROOT / ".github/workflows/nightly-autofix.yml").read_text(encoding="utf-8"))
_SHELL = pytest.mark.skipif(sys.platform == "win32", reason="runs the workflow's bash scripts")


def _find_step() -> dict:
    return next(s for s in _AUTOFIX["jobs"]["diagnose"]["steps"] if s.get("id") == "find")


def _claude_step() -> dict:
    return next(s for s in _AUTOFIX["jobs"]["diagnose"]["steps"] if s.get("id") == "claude")


def _run_find_step(
    tmp_path: Path,
    *,
    issue_payload: dict,
    comments_payload: list[dict],
    input_issue: str = "42",
    run_id: str = "",
) -> tuple[dict[str, str], str]:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    issue_json_path = tmp_path / "issue.json"
    comments_json_path = tmp_path / "comments.json"
    issue_json_path.write_text(json.dumps(issue_payload), encoding="utf-8")
    comments_json_path.write_text(json.dumps(comments_payload), encoding="utf-8")

    fake_gh = fake_bin / "gh"
    fake_gh.write_text(
        f"""#!/usr/bin/env bash
set -euo pipefail
if [ "$1" = "label" ]; then
  exit 0
elif [ "$1" = "pr" ] && [ "$2" = "list" ]; then
  exit 0
elif [ "$1" = "api" ]; then
  shift
  while [[ "$1" == --* ]]; do shift; done
  if [[ "$1" == */comments* ]]; then
    cat "{comments_json_path}"
  else
    cat "{issue_json_path}"
  fi
  exit 0
fi
exit 0
""",
        encoding="utf-8",
    )
    fake_gh.chmod(fake_gh.stat().st_mode | stat.S_IEXEC)

    gh_output = tmp_path / "github_output.txt"
    gh_output.write_text("", encoding="utf-8")
    runner_temp = tmp_path / "runner_temp"
    runner_temp.mkdir()

    env = {
        **os.environ,
        "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}",
        "GH_TOKEN": "test-token",
        "GH_REPO": "gunkl/ClimateAdvisor",
        "GH_OWNER": "gunkl",
        "RUN_ID": run_id,
        "INPUT_ISSUE": input_issue,
        "GITHUB_OUTPUT": str(gh_output),
        "RUNNER_TEMP": str(runner_temp),
    }
    res = subprocess.run(
        ["bash", "-e", "-c", _find_step()["run"]],
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    outputs = {}
    for line in gh_output.read_text(encoding="utf-8").splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            outputs[k] = v
    return outputs, res.stdout


@_SHELL
def test_find_filters_untrusted_comments_and_ignores_spoofed_run_id(tmp_path: Path) -> None:
    issue = {
        "number": 42,
        "title": "Nightly failure: unit test",
        "user": {"login": "github-actions[bot]"},
        "body": "Failure details\n<!-- nightly-run: 1001 -->",
    }
    comments = [
        {
            "user": {"login": "github-actions[bot]"},
            "created_at": "2026-11-28T06:30:00Z",
            "body": "Same failure again\n<!-- nightly-run: 1002 -->",
        },
        {
            "user": {"login": "external-user"},
            "created_at": "2026-11-28T06:35:00Z",
            "body": "UNTRUSTED_MARKER\n<!-- nightly-run: 9999 -->",
        },
        {
            "user": {"login": "gunkl"},
            "created_at": "2026-11-28T06:40:00Z",
            "body": "Owner note: please check shard 2",
        },
    ]

    outputs, _ = _run_find_step(tmp_path, issue_payload=issue, comments_payload=comments, input_issue="42")

    assert outputs["issue"] == "42"
    assert outputs["run_id"] == "1002"
    issue_text = Path(outputs["issue_file"]).read_text(encoding="utf-8")
    assert "Failure details" in issue_text
    assert "Same failure again" in issue_text
    assert "Owner note: please check shard 2" in issue_text
    assert "UNTRUSTED_MARKER" not in issue_text
    assert "9999" not in issue_text


@_SHELL
def test_find_refuses_issue_opened_by_untrusted_author(tmp_path: Path) -> None:
    issue = {
        "number": 99,
        "title": "Fake nightly failure",
        "user": {"login": "external-user"},
        "body": "Fake body\n<!-- nightly-run: 1234 -->",
    }

    outputs, stdout = _run_find_step(tmp_path, issue_payload=issue, comments_payload=[], input_issue="99")

    assert "issue" not in outputs
    assert "refusing auto-diagnosis" in stdout


def test_autofix_restricts_gh_tool_and_uses_filtered_issue_file() -> None:
    step = _claude_step()
    claude_args = step["with"]["claude_args"]
    prompt = step["with"]["prompt"]

    assert "--permission-mode default" in claude_args
    assert "Bash(gh:*)" not in claude_args
    assert "Bash(gh issue view" not in claude_args
    assert "Bash(gh api" not in claude_args
    assert "gh issue view" not in prompt
    assert "${{ steps.find.outputs.issue_file }}" in prompt


@_SHELL
def test_workflow_run_mode_ignores_untrusted_run_id_comment_on_unrelated_issue(tmp_path: Path) -> None:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()

    issues = {
        "10": {
            "number": 10,
            "title": "Unrelated nightly issue",
            "user": {"login": "github-actions[bot]"},
            "body": "Old failure\n<!-- nightly-run: 5000 -->",
        },
        "11": {
            "number": 11,
            "title": "Real nightly issue",
            "user": {"login": "github-actions[bot]"},
            "body": "Current failure\n<!-- nightly-run: 7777 -->",
        },
    }
    comments = {
        "10": [
            {
                "user": {"login": "external-user"},
                "created_at": "2026-11-28T07:00:00Z",
                "body": "<!-- nightly-run: 7777 -->",
            }
        ],
        "11": [],
    }
    for num, payload in issues.items():
        (tmp_path / f"issue_{num}.json").write_text(json.dumps(payload), encoding="utf-8")
    for num, payload in comments.items():
        (tmp_path / f"comments_{num}.json").write_text(json.dumps(payload), encoding="utf-8")

    fake_gh = fake_bin / "gh"
    fake_gh.write_text(
        f"""#!/usr/bin/env bash
set -euo pipefail
if [ "$1" = "label" ]; then
  exit 0
elif [ "$1" = "pr" ] && [ "$2" = "list" ]; then
  exit 0
elif [ "$1" = "issue" ] && [ "$2" = "list" ]; then
  printf '10\\n11\\n'
  exit 0
elif [ "$1" = "api" ]; then
  shift
  while [[ "$1" == --* ]]; do shift; done
  if [[ "$1" =~ issues/([0-9]+)/comments ]]; then
    cat "{tmp_path}/comments_${{BASH_REMATCH[1]}}.json"
  elif [[ "$1" =~ issues/([0-9]+)$ ]]; then
    cat "{tmp_path}/issue_${{BASH_REMATCH[1]}}.json"
  fi
  exit 0
fi
exit 0
""",
        encoding="utf-8",
    )
    fake_gh.chmod(fake_gh.stat().st_mode | stat.S_IEXEC)

    gh_output = tmp_path / "github_output.txt"
    gh_output.write_text("", encoding="utf-8")
    runner_temp = tmp_path / "runner_temp"
    runner_temp.mkdir()

    env = {
        **os.environ,
        "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}",
        "GH_TOKEN": "test-token",
        "GH_REPO": "gunkl/ClimateAdvisor",
        "GH_OWNER": "gunkl",
        "RUN_ID": "7777",
        "INPUT_ISSUE": "",
        "GITHUB_OUTPUT": str(gh_output),
        "RUNNER_TEMP": str(runner_temp),
    }
    subprocess.run(["bash", "-e", "-c", _find_step()["run"]], env=env, check=True, capture_output=True, text=True)
    outputs = dict(line.split("=", 1) for line in gh_output.read_text(encoding="utf-8").splitlines() if "=" in line)
    assert outputs["issue"] == "11"
    assert outputs["run_id"] == "7777"
