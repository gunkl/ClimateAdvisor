"""#1848 (2026-12-07/08 nightlies): nightly failures that ended in silence.

Occupant first: nothing here changes a house. The nightly is how a rare failure is found before a customer finds it,
and three of its failures said nothing useful:

1. the auto-diagnosis of #1848 finished cleanly after 28 turns without posting anything, and the issue heard nothing;
2. the four tool calls its permission rules refused were refused for their shell form (`cd`, `;`, `>`, `VAR=`);
3. #1848 itself said "no failing test line found" when GitHub's test machine had shut down partway through;
4. run 47900163342 never started (``startup_failure``, no job), so no issue was filed at all.

These tests run the real step scripts under bash with a fake ``gh`` (the harness of ``test_nightly_shards_1740``) and
pin the wiring by parsing the YAML.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from tests.test_autodiag_failure_1625 import _result, autodiag
from tests.test_nightly_autofix_trusted_1760 import _find, _issue, _marker
from tests.test_nightly_shards_1740 import _AUTOFIX, _JOBS, _ROOT, _SHELL, _close, _fake_env, _report, _script, _sig

_DIAG = _AUTOFIX["jobs"]["diagnose"]
_DIAG_STEPS = _DIAG["steps"]
_NO_COMMENT_STEP = "Report a diagnosis that finished without a comment"
_STARTUP_PATH = _ROOT / ".github/workflows/nightly-startup-check.yml"


def _startup_wf() -> dict:
    return yaml.safe_load(_STARTUP_PATH.read_text(encoding="utf-8"))


def _step(name: str) -> dict:
    return next(s for s in _DIAG_STEPS if s.get("name") == name)


def _write_gh(tmp_path: Path, body: str) -> dict[str, str]:
    """A fake gh that applies --jq with the real jq (as gh does) and serves files from $FAKE_DIR."""
    return _fake_env(tmp_path, "#!/usr/bin/env bash\n" + body)


_JQ_GH = r"""d="$FAKE_DIR"; echo "$*" >> "$d/calls.log"
jqexpr=""; pos=(); args=("$@")
for ((i=0;i<${#args[@]};i++)); do
  case "${args[$i]}" in
    --jq) jqexpr="${args[$((i+1))]}"; i=$((i+1)) ;;
    --paginate) ;;
    --json|--state|--search|--label|--title|--body|--body-file|--add-label|--color|--description) i=$((i+1)) ;;
    *) pos+=("${args[$i]}") ;;
  esac
done
emit() {
  [ -f "$1" ] || { echo "HTTP 404: $1" >&2; exit 1; }
  if [ -n "$jqexpr" ]; then jq -r "$jqexpr" "$1"; else cat "$1"; fi
}
"""


# ── 1. the diagnosis never ends silently ─────────────────────────────────────────────────────────────────────────
def test_the_no_comment_text_names_the_refused_calls_and_the_run_but_never_the_transcript():
    msgs = [
        {"type": "assistant", "message": {"content": "private transcript text"}},
        _result(
            is_error=False,
            num_turns=28,
            permission_denials=[
                {"tool_name": "Bash", "tool_input": {"command": "cd /w/r; gh run view 4812 --log-failed > /tmp/f.log"}},
                {"tool_name": "Bash", "tool_input": {"command": "CA_HA_WORKERS=4 python3 scripts/test.py ha x"}},
                {
                    "tool_name": "Bash",
                    "tool_input": {"command": "echo <!-- nightly-run: 5 --> sk-ant-oat01-" + "A" * 4},
                },
            ],
        ),
    ]
    text = autodiag.no_comment_text(msgs, "https://example/runs/77")
    assert text.startswith("The automatic diagnosis of this nightly failure finished after 28 turns without posting")
    assert "refused 3 of its tool calls" in text
    assert "- `Bash: cd /w/r; gh run view 4812 --log-failed > /tmp/f.log`" in text
    assert "CA_HA_WORKERS=4 python3 scripts/test.py ha x" in text
    assert "https://example/runs/77" in text
    assert "private transcript" not in text and "sk-ant" not in text and "<!--" not in text


def test_a_stopped_diagnosis_says_so_and_the_count_is_right_past_the_listed_50():
    many = [{"tool_name": "Bash", "tool_input": {"command": f"c{i}"}} for i in range(60)]
    msgs = [_result(is_error=False, num_turns=9, permission_denials=many)]
    stopped = autodiag.no_comment_text(msgs, "u", "cancelled")
    assert stopped.startswith("The automatic diagnosis of this nightly failure was stopped after 9 turns without")
    assert "refused 60 of its tool calls (the first 50 are listed)" in stopped
    assert stopped.count("\n- `Bash: c") == 50
    assert autodiag.no_comment_text(msgs, "u", "failure").startswith(
        "The automatic diagnosis of this nightly failure ended with an error"
    )
    assert "finished after 9 turns" in autodiag.no_comment_text(msgs, "u", "success")
    assert "(the first" not in autodiag.no_comment_text([_result(permission_denials=many[:3])], "u")


def test_the_no_comment_text_without_refusals_still_says_what_happened(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("EXEC_FILE", str(tmp_path / "missing.json"))
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setenv("RUN_URL", "https://example/runs/78")
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    autodiag.main_no_comment()
    out = capsys.readouterr().out
    assert "finished without posting a diagnosis here" in out and "No tool call was refused" in out
    assert "https://example/runs/78" in out and out in summary.read_text(encoding="utf-8")


def test_the_no_comment_step_runs_after_every_diagnosis_and_after_the_failure_report():
    names = [s.get("name") for s in _DIAG_STEPS]
    i = names.index(_NO_COMMENT_STEP)
    assert names.index("Diagnose and propose a fix") < names.index("Report why the diagnosis could not run") < i
    step = _DIAG_STEPS[i]
    # skipped when the failure report posted (its output, not a read of the comments that could fail)
    assert step["if"] == "${{ always() && steps.find.outputs.issue && steps.report_failure.outputs.posted != '1' }}"
    assert "--no-comment" in step["run"] and "needs-human" in step["run"]
    assert step["env"]["STARTED"] == "${{ steps.find.outputs.started }}"
    assert step["env"]["AGENT"] == "claude[bot]"  # only the agent's comment is a diagnosis
    assert step["env"]["OUTCOME"] == "${{ steps.claude.outcome }}"
    # the failure report still runs only on a real error
    report = _step("Report why the diagnosis could not run")
    assert report["id"] == "report_failure"
    assert report["if"] == "${{ failure() && steps.find.outputs.issue }}"
    # no new permission: the job's issues: write covers the comment and the label
    assert _DIAG["permissions"]["issues"] == "write" and len(_DIAG["permissions"]) == 5


@_SHELL
def test_the_find_step_records_when_it_started_only_with_its_other_outputs(tmp_path):
    issues = {7: _issue(7, body=_marker(900))}
    proc, out, _, _ = _find(tmp_path / "a", event="workflow_run", run_id="900", issues=issues)
    assert proc.returncode == 0, proc.stderr
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", out["started"])
    proc, out, _, _ = _find(tmp_path / "b", event="workflow_dispatch", input_issue="7", issues={7: _issue(7)})
    assert proc.returncode != 0 and not out  # a refused run still writes no output at all


@_SHELL
@pytest.mark.parametrize(("comment_ok", "posted"), [(True, True), (False, False)])
def test_the_failure_report_says_posted_only_when_its_comment_went_up(tmp_path, comment_ok, posted):
    e = _write_gh(
        tmp_path,
        _JQ_GH
        + r"""case "${pos[0]} ${pos[1]:-}" in
  "issue comment") [ -e "$d/comment_fails" ] && { echo "HTTP 502" >&2; exit 1; }; echo ok ;;
  "issue edit") exit 0 ;;
  *) echo "unexpected gh $*" >&2; exit 1 ;;
esac
""",
    )
    if not comment_ok:
        (Path(e["FAKE_DIR"]) / "comment_fails").write_text("")
    out = tmp_path / "out.txt"
    out.write_text("")
    env = {**e, "ISSUE": "7", "EXEC_FILE": str(tmp_path / "none.json"), "RUNNER_TEMP": str(tmp_path)}
    env |= {"RUN_URL": "u", "GITHUB_OUTPUT": str(out)}
    env.pop("GITHUB_STEP_SUMMARY", None)
    step = _step("Report why the diagnosis could not run")
    subprocess.run(["bash", "-c", step["run"]], env=env, cwd=_ROOT, check=True, capture_output=True)
    assert ("posted=1" in out.read_text()) is posted


def _no_comment(tmp_path: Path, comments: list[dict]) -> tuple[str, str]:
    e = _write_gh(
        tmp_path,
        _JQ_GH
        + r"""case "${pos[0]} ${pos[1]:-}" in
  "api repos/o/r/issues/7/comments"*) emit "$d/comments.json" ;;
  "issue comment") printf '%s\n' "$*" >> "$d/commented.txt" ;;
  "issue edit") printf '%s\n' "$*" >> "$d/edited.txt" ;;
  *) echo "unexpected gh $*" >&2; exit 1 ;;
esac
""",
    )
    fake = Path(e["FAKE_DIR"])
    (fake / "comments.json").write_text(json.dumps(comments), encoding="utf-8")
    exec_file = tmp_path / "exec.json"
    exec_file.write_text(
        json.dumps(
            [_result(is_error=False, permission_denials=[{"tool_name": "Bash", "tool_input": {"command": "x"}}])]
        ),
    )
    step = _step(_NO_COMMENT_STEP)
    env = {
        **e,
        "ISSUE": "7",
        "STARTED": "2026-12-08T19:03:30Z",
        "AGENT": step["env"]["AGENT"],
        "OUTCOME": "success",
        "EXEC_FILE": str(exec_file),
        "RUNNER_TEMP": str(tmp_path),
        "RUN_URL": "https://example/runs/77",
    }
    env.pop("GITHUB_STEP_SUMMARY", None)
    subprocess.run(["bash", "-c", step["run"]], env=env, cwd=_ROOT, check=True, capture_output=True)
    read = lambda n: (fake / n).read_text() if (fake / n).exists() else ""  # noqa: E731
    return read("commented.txt"), read("edited.txt")


def _c(login: str, at: str, updated: str | None = None) -> dict:
    return {"user": {"login": login}, "created_at": at, "updated_at": updated or at, "body": "b"}


@_SHELL
@pytest.mark.parametrize(
    ("comments", "posts"),
    [
        ([], True),  # the #1848 case: nothing posted
        ([_c("claude[bot]", "2026-12-08T19:40:00Z")], False),  # the diagnosis commented
        # an unrelated bot comment (a re-run's "same failure again", close-resolved) is not a diagnosis; the failure
        # report's own comment is handled by its posted output (the step's `if`)
        ([_c("github-actions[bot]", "2026-12-08T19:41:00Z")], True),
        ([_c("claude[bot]", "2026-12-08T10:00:00Z")], True),  # an earlier run's comment does not count
        # the agent edited its earlier comment during this run (`gh issue comment --edit-last`)
        ([_c("claude[bot]", "2026-12-08T10:00:00Z", "2026-12-08T19:50:00Z")], False),
        ([_c("stranger", "2026-12-08T19:40:00Z")], True),  # nor does anyone else's
    ],
)
def test_the_issue_hears_once_when_the_diagnosis_posted_nothing(tmp_path, comments, posts):
    commented, edited = _no_comment(tmp_path, comments)
    assert bool(commented) is posts and bool(edited) is posts
    if posts:
        assert "issue comment 7" in commented and "--add-label needs-human" in edited


# ── 2. fewer refusals: the prompt says how to run commands ───────────────────────────────────────────────────────
def test_the_prompt_asks_for_one_plain_command_per_call_and_the_grep_tool():
    prompt = _step("Diagnose and propose a fix")["with"]["prompt"]
    flat = " ".join(prompt.split())
    assert "run ONE plain command per Bash call" in flat
    for form in ("No `cd`", "`;`, `&&` or `|`", "redirection with `>`", "no `VAR=value` prefix"):
        assert form in flat, form
    assert "gh run view ${{ steps.find.outputs.run_id }} --log-failed" in flat
    assert "gh run view ${{ steps.find.outputs.run_id }} --log --job <job id>" in flat
    assert "with the Grep tool" in flat
    # the rule comes before the method, so it is read first
    assert flat.index("ONE plain command") < flat.index("1. Evidence first.")


# ── 3. a machine that shut down is named as that ────────────────────────────────────────────────────────────────
_SHUTDOWN_LOG = (
    "tests_ha/test_a.py ........ [ 96%]\n"
    "##[error]The runner has received a shutdown signal. This can happen when the runner service is stopped, or a "
    "manually started runner is canceled.\n##[error]The operation was canceled.\n"
)


@_SHELL
def test_a_runner_shutdown_is_named_with_no_test_failing_and_a_rerun_as_the_fix(tmp_path):
    text = _report(tmp_path, [(31, "ha-lifecycle", "failure", 1900)], {31: _SHUTDOWN_LOG}, GENERATED="success")
    assert (
        "- `ha-lifecycle` stopped because GitHub's test machine shut down or was lost partway through, with no test "
        "failing. This is on GitHub's side; re-running the job is the usual fix." in text
    )
    assert "no failing test line found" not in text and "timed out" not in text
    assert "(test machine shut down)" in text


@_SHELL
def test_a_cancelled_job_whose_machine_was_lost_is_not_called_a_timeout(tmp_path):
    e = tmp_path / "fake"
    e.mkdir()
    (e / "annotations_32.txt").write_text(
        "The hosted runner: GitHub Actions 12 lost communication with the server. Anything in your workflow ...\n"
    )
    text = _report(tmp_path, [(32, "generated-days (shard 3/4)", "cancelled", 2000)], {32: ""})
    assert "`generated-days (shard 3/4)` stopped because GitHub's test machine shut down or was lost" in text
    assert "timed out or was cancelled" not in text and "(timed out)" not in text


@_SHELL
def test_a_shutdown_after_a_failing_test_keeps_the_test_and_says_so(tmp_path):
    log = "FAILED tests_ha/test_x.py::test_y - boom\n" + _SHUTDOWN_LOG
    text = _report(tmp_path, [(33, "ha-lifecycle", "failure", 1900)], {33: log})
    assert "- `tests_ha/test_x.py::test_y`" in text and "after the failing tests listed here" in text


@_SHELL
def test_shutdowns_share_a_signature_of_their_own(tmp_path):
    night1 = _sig(_report(tmp_path / "a", [(41, "ha-lifecycle", "failure", 1900)], {41: _SHUTDOWN_LOG}))
    night2 = _sig(_report(tmp_path / "b", [(42, "ha-lifecycle", "cancelled", 100)], {42: "x\n" + _SHUTDOWN_LOG}))
    assert night1 == night2  # the same job's machine lost on another night comments on the same issue
    plain = _sig(_report(tmp_path / "c", [(43, "ha-lifecycle", "failure", 100)], {43: "no test line\n"}))
    timeout = _sig(_report(tmp_path / "d", [(44, "ha-lifecycle", "cancelled", 3600)], {44: "slow\n"}))
    other = _sig(_report(tmp_path / "e", [(45, "surfaces (shard 2/4)", "failure", 100)], {45: _SHUTDOWN_LOG}))
    assert len({night1, plain, timeout, other}) == 4


def test_report_failure_reads_annotations_and_never_reruns_anything():
    job = _JOBS["report-failure"]
    assert job["permissions"] == {"issues": "write", "actions": "read", "checks": "read"}
    script = _script("report-failure", "File (or update)")
    assert "check-runs/$id/annotations" in script
    assert "rerun" not in script and "run rerun" not in script and "actions: write" not in json.dumps(job)


# ── 4. a scheduled nightly that never started is filed ───────────────────────────────────────────────────────────
def _iso(hours_ago: float) -> str:
    return (datetime.now(UTC) - timedelta(hours=hours_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _nrun(rid: int, conclusion="startup_failure", hours_ago=10.0, **over) -> dict:
    return {
        "id": rid,
        "path": ".github/workflows/nightly.yml",
        "head_repository": {"full_name": "o/r"},
        "head_branch": "main",
        "event": "schedule",
        "status": "completed",
        "conclusion": conclusion,
        "created_at": _iso(hours_ago),
        "head_sha": f"sha{rid}",
    } | over


_STARTUP_GH = (
    _JQ_GH
    + r"""case "${pos[0]} ${pos[1]:-}" in
  "label create") exit 0 ;;
  "api repos/o/r") emit "$d/repo.json" ;;
  "api repos/o/r/actions/workflows/nightly.yml/runs"*) emit "$d/runs.json" ;;
  "api repos/o/r/actions/runs/"*"/jobs"*) n="${pos[1]#repos/o/r/actions/runs/}"; emit "$d/jobs_${n%%/*}.json" ;;
  "api repos/o/r/issues?"*) emit "$d/issues.json" ;;
  "api repos/o/r/issues/comments"*) emit "$d/comments.json" ;;
  "issue list") cat "$d/open_with_sig.txt" 2>/dev/null || true ;;
  "issue create") printf '%s\n' "$*" >> "$d/created.txt"; echo x >> "$d/n_created"
                  n=$(( $(wc -l < "$d/n_created") + 500 )); echo "https://github.com/o/r/issues/$n" ;;
  "issue comment") printf '%s\n' "$*" >> "$d/commented.txt" ;;
  *) echo "unexpected gh $*" >&2; exit 1 ;;
esac
"""
)


def _startup(
    tmp_path: Path, runs: list[dict], jobs=None, issues=(), comments=(), open_issue="", default_branch="main"
) -> SimpleNamespace:
    """Run the startup check; ``comments=None`` makes the comments read fail, ``default_branch=None`` the repo read."""
    e = _write_gh(tmp_path, _STARTUP_GH)
    fake = Path(e["FAKE_DIR"])
    if default_branch is not None:
        (fake / "repo.json").write_text(json.dumps({"default_branch": default_branch}))
    (fake / "runs.json").write_text(json.dumps({"workflow_runs": runs}))
    for rid, count in (jobs or {}).items():
        (fake / f"jobs_{rid}.json").write_text(json.dumps({"total_count": count, "jobs": []}))
    (fake / "issues.json").write_text(json.dumps(list(issues)))
    if comments is not None:
        (fake / "comments.json").write_text(json.dumps(list(comments)))
    (fake / "open_with_sig.txt").write_text(open_issue)
    step = _startup_wf()["jobs"]["check"]["steps"][0]
    assert "${{" not in step["run"]
    # no DEFAULT_BRANCH: a schedule event has no repository payload, so the step reads it from the API
    env = {
        **e,
        "SERVER_URL": "https://github.com",
        "BOT": step["env"]["BOT"],
        "LOOKBACK_HOURS": step["env"]["LOOKBACK_HOURS"],
    }
    work = tmp_path / "work"
    work.mkdir()
    env.pop("DEFAULT_BRANCH", None)
    proc = subprocess.run(["bash", "-e", "-c", step["run"]], env=env, cwd=work, capture_output=True, text=True)
    read = lambda n: (fake / n).read_text() if (fake / n).exists() else ""  # noqa: E731
    return SimpleNamespace(
        proc=proc, created=read("created.txt"), commented=read("commented.txt"), calls=read("calls.log")
    )


@_SHELL
def test_a_scheduled_run_that_never_started_is_filed_without_a_diagnosis_marker(tmp_path):
    r = _startup(tmp_path, [_nrun(47900163342)])
    assert r.proc.returncode == 0, r.proc.stderr
    assert "Nightly failure " in r.created and ": the nightly run did not start" in r.created
    assert "https://github.com/o/r/actions/runs/47900163342" in r.created and "has no logs" in r.created
    assert "--label nightly-failure" in r.created
    assert re.search(r"<!-- nightly-signature: [0-9a-f]{12} -->", r.created)
    assert "<!-- nightly-startup-failure: 47900163342 -->" in r.created
    # no nightly-run marker: the auto-diagnosis never picks this issue (there is nothing to diagnose)
    assert "nightly-run:" not in r.created


@_SHELL
def test_a_run_already_reported_by_the_bot_is_not_filed_again_but_a_strangers_marker_does_not_count(tmp_path):
    marker = "<!-- nightly-startup-failure: 47900163342 -->"
    bot = {"user": {"login": "github-actions[bot]"}, "body": f"x {marker}"}
    r = _startup(tmp_path / "a", [_nrun(47900163342)], comments=[bot])
    assert r.proc.returncode == 0 and not r.created and not r.commented
    r = _startup(tmp_path / "b", [_nrun(47900163342)], issues=[bot | {"pull_request": None}])
    assert r.proc.returncode == 0 and not r.created and not r.commented
    stranger = {"user": {"login": "stranger"}, "body": marker}
    r = _startup(tmp_path / "c", [_nrun(47900163342)], comments=[stranger])
    assert "nightly-startup-failure: 47900163342" in r.created
    # nor does a stranger's issue that carries the marker
    r = _startup(tmp_path / "d", [_nrun(47900163342)], issues=[stranger | {"pull_request": None}])
    assert "nightly-startup-failure: 47900163342" in r.created
    # the bot's issues are read whatever their labels, so a removed nightly-failure label cannot cause a duplicate
    assert "labels=" not in r.calls and "issues?state=all&since=" in r.calls


@_SHELL
def test_repeats_comment_on_the_open_issue_and_two_new_runs_make_one_issue(tmp_path):
    r = _startup(tmp_path / "a", [_nrun(5)], open_issue="88\n")
    assert not r.created and "issue comment 88" in r.commented and "nightly-startup-failure: 5 -->" in r.commented
    r = _startup(tmp_path / "b", [_nrun(7, hours_ago=5), _nrun(6, hours_ago=30)])
    assert r.created.count("issue create") == 1 and "nightly-startup-failure: 6 -->" in r.created  # oldest first
    assert "issue comment 501" in r.commented and "nightly-startup-failure: 7 -->" in r.commented


@_SHELL
def test_only_this_repositorys_own_scheduled_runs_that_never_started_count(tmp_path):
    runs = [
        _nrun(1, conclusion="failure"),  # a failure with jobs: report-failure filed it
        _nrun(2, conclusion="failure"),  # a failure with no job: never reached report-failure
        _nrun(10, conclusion="cancelled"),  # cancelled by a person while queued (no job): not a failure to start
        _nrun(3, conclusion="success"),
        _nrun(4, event="workflow_dispatch"),
        _nrun(5, head_repository={"full_name": "fork/r"}),
        _nrun(6, head_branch="feature"),
        _nrun(7, hours_ago=100),  # older than the look-back
        _nrun(8, status="in_progress", conclusion=None),
        _nrun(9, path=".github/workflows/other.yml"),
    ]
    r = _startup(tmp_path, runs, jobs={1: 6, 2: 0, 10: 0})
    assert r.proc.returncode == 0, r.proc.stderr
    filed = sorted(re.findall(r"nightly-startup-failure: (\d+) -->", r.created + r.commented))
    assert filed == ["2"]
    assert "runs/1/jobs" in r.calls and "runs/3/jobs" not in r.calls and "runs/10/jobs" not in r.calls


@_SHELL
def test_the_default_branch_is_read_from_the_api_and_an_unreadable_one_stops_the_check(tmp_path):
    runs = [_nrun(1, head_branch="trunk"), _nrun(2, head_branch="main")]
    r = _startup(tmp_path / "a", runs, default_branch="trunk")
    assert r.proc.returncode == 0, r.proc.stderr
    assert sorted(re.findall(r"nightly-startup-failure: (\d+) -->", r.created + r.commented)) == ["1"]
    r = _startup(tmp_path / "b", runs, default_branch=None)
    assert r.proc.returncode != 0 and "::error::Could not read the default branch" in r.proc.stdout
    assert not r.created and "workflows/nightly.yml/runs" not in r.calls
    r = _startup(tmp_path / "c", runs, default_branch="")
    assert r.proc.returncode != 0 and not r.created


@_SHELL
def test_nothing_to_report_reads_no_issues(tmp_path):
    r = _startup(tmp_path, [_nrun(3, conclusion="success")])
    assert r.proc.returncode == 0 and not r.created and "issues" not in r.calls


@_SHELL
def test_a_failed_read_of_what_was_reported_files_nothing(tmp_path):
    r = _startup(tmp_path, [_nrun(5)], comments=None)
    assert r.proc.returncode != 0 and not r.created and not r.commented


def test_the_startup_check_is_scheduled_least_privilege_and_starts_no_diagnosis():
    wf = _startup_wf()
    assert wf[True]["schedule"] and "workflow_dispatch" in wf[True]  # PyYAML reads `on:` as True
    assert wf["permissions"] == {}
    job = wf["jobs"]["check"]
    assert job["permissions"] == {"issues": "write", "actions": "read"}
    assert wf["concurrency"]["cancel-in-progress"] is False
    assert int(job["steps"][0]["env"]["LOOKBACK_HOURS"]) >= 48  # well over the 6-hour interval
    # the auto-diagnosis starts only from the nightly itself, never from this check
    # (Issues #1970 and #1972 added scheduled workflows that file nightly-failure issues the same way;
    # the startup check itself is never one.)
    triggers = _AUTOFIX[True]["workflow_run"]["workflows"]
    assert triggers[0] == "Nightly generated days and real-HA tier"
    assert set(triggers) <= {
        "Nightly generated days and real-HA tier",
        "Weekly mutation testing",
        "Nightly timezone and unit matrix",
    }


@_SHELL
def test_a_green_nightly_closes_the_did_not_start_issue(tmp_path):
    body = (
        "The scheduled nightly run did not start: https://x/runs/5.\n\n**Jobs:** none started (startup_failure)\n\n"
        "<!-- nightly-signature: bbbbbbbbbbbb -->\n<!-- nightly-startup-failure: 5 -->\n"
    )
    (tmp_path / "fake").mkdir()
    (tmp_path / "fake" / "labels_52.txt").write_text("needs-human\n")
    closed, commented = _close(tmp_path, {51: body, 52: body, 53: body.replace("<!-- nightly-signature", "<!-- x")})
    assert re.findall(r"issue close (\d+) --reason completed", closed) == ["51"]
    assert "51 " in commented and "started and is green again" in commented


def test_the_new_workflow_is_documented():
    dev = (_ROOT / "docs/DEVELOPMENT.md").read_text(encoding="utf-8")
    assert "nightly-startup-check.yml" in dev and "test machine shut down" in dev
    assert os.path.basename(__file__) in dev or "#1848" in dev
