"""#1848 (2026-12-07/08 nightlies): nightly failures that ended in silence.

Occupant first: nothing here changes a house. The nightly is how a rare failure is found before a customer finds it,
and two of its failures said nothing useful:

1. #1848 said "no failing test line found" when GitHub's test machine had shut down partway through;
2. run 47900163342 never started (``startup_failure``, no job), so no issue was filed at all.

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

import yaml

from tests.test_nightly_shards_1740 import _JOBS, _ROOT, _SHELL, _close, _fake_env, _report, _script, _sig

_STARTUP_PATH = _ROOT / ".github/workflows/nightly-startup-check.yml"


def _startup_wf() -> dict:
    return yaml.safe_load(_STARTUP_PATH.read_text(encoding="utf-8"))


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
# ── 2. fewer refusals: the prompt says how to run commands ───────────────────────────────────────────────────────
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
    # no nightly-run marker: there are no logs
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
