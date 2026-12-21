"""``scripts/ci_checks.toml`` and ``.github/workflows/validate.yml`` must describe the same PR gate (Issue #1971).

`python scripts/test.py check` runs the manifest; CI runs the workflow. If one gains or loses a check without the other,
a push can pass locally and fail in CI (or the reverse), which is what the manifest exists to prevent.
"""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parent.parent
WORKFLOW = REPO / ".github" / "workflows" / "validate.yml"
PRE_COMMIT = REPO / ".pre-commit-config.yaml"


def _load_ci_check():
    spec = importlib.util.spec_from_file_location("ca_ci_check_parity", REPO / "scripts" / "ci_check.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve their own module through sys.modules
    spec.loader.exec_module(module)
    return module


ci_check = _load_ci_check()
MANIFEST = ci_check.load_manifest()
WORKFLOW_DOC = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
JOBS = WORKFLOW_DOC["jobs"]

# Jobs that only collect results or report on timing; they run no check of their own.
VERDICT_JOBS = {"validate-and-test", "ha-real", "ci-timing"}
# The PR gate: every job the verdict jobs wait for, plus the sliced real-HA job behind ha-real.
GATE_JOBS = ({n for j in ("validate-and-test", "ha-real") for n in JOBS[j]["needs"]}) - VERDICT_JOBS

# CI-only plumbing: no local twin (the manifest's own steps run uv on demand, the checkout is the working tree, the
# coverage data stays on disk between steps). Each entry says why, so adding to this list is a visible decision.
ALLOWED_ACTIONS = {
    "actions/checkout": "the working tree is the checkout",
    "astral-sh/setup-uv": "uv is a local prerequisite; `check` fails with an install hint when it is missing",
    "actions/setup-node": "Node is a local prerequisite pinned in [tools] (compared below)",
    "actions/upload-artifact": "coverage data stays in reports/ between steps locally",
    "actions/download-artifact": "coverage data stays in reports/ between steps locally",
}
ALLOWED_RUN_STEPS = {
    "Install test dependencies": "`uv run --locked` syncs the environment on demand",
    "Install test dependencies (coverage)": "`uv run --locked` syncs the environment on demand",
}


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _manifest_strings(step) -> list[str]:
    if step.ci_contains:
        return [_norm(s) for s in step.ci_contains]
    joined = [" ".join(argv) for argv in step.commands]
    return [_norm(j.replace("{uv}", "uv").replace("{py}", "python3")) for j in joined]


def _job_run_text(job: dict) -> str:
    return _norm("\n".join(s["run"] for s in job["steps"] if "run" in s))


def test_gate_jobs_are_what_the_manifest_names():
    assert {"lint", "unit", "tz-matrix", "isolated", "coverage", "typing", "ha-slice"} == GATE_JOBS, (
        "The set of PR-gate jobs in validate.yml changed. Add the new job's checks to scripts/ci_checks.toml "
        "(or list the job here with the reason it has no local twin)."
    )


def test_every_manifest_step_with_a_ci_job_is_in_that_job():
    for step in MANIFEST.steps:
        if step.local_only:
            assert step.reason, f"{step.name}: local_only needs a reason"
            assert not step.ci_job
            continue
        assert step.ci_job in GATE_JOBS, f"{step.name}: ci_job {step.ci_job!r} is not a PR-gate job in validate.yml"
        run_text = _job_run_text(JOBS[step.ci_job])
        for needle in _manifest_strings(step):
            assert needle in run_text, f"{step.name}: {needle!r} is not in the {step.ci_job} job's run steps"


def test_every_ci_step_of_a_gate_job_is_in_the_manifest_or_allowlisted():
    for job_name in sorted(GATE_JOBS):
        manifest_text = [s for st in MANIFEST.steps if st.ci_job == job_name for s in _manifest_strings(st)]
        for step in JOBS[job_name]["steps"]:
            label = f"{job_name}: {step.get('name', step.get('uses', '?'))}"
            if "uses" in step:
                action = step["uses"].split("@")[0]
                assert action in ALLOWED_ACTIONS, f"{label}: action {action} has no manifest step or allowlist entry"
                continue
            if step.get("name") in ALLOWED_RUN_STEPS:
                continue
            run = _norm(step["run"])
            assert any(needle in run for needle in manifest_text), (
                f"{label}: this CI step has no entry in scripts/ci_checks.toml. Add it there so `check` runs it."
            )


def test_every_ci_run_step_is_claimed_by_a_step_of_its_job_and_every_job_has_manifest_steps():
    for job_name in GATE_JOBS:
        assert any(s.ci_job == job_name for s in MANIFEST.steps), f"{job_name} has no step in scripts/ci_checks.toml"


def test_node_scripts_match_exactly():
    in_ci = set(re.findall(r"\bnode (tests/\S+)", _job_run_text(JOBS["lint"])))
    in_manifest = {argv[1] for s in MANIFEST.steps for argv in s.commands if argv[0] == "node" and len(argv) > 1}
    assert in_ci == in_manifest, (
        f"node checks differ. Only in CI: {sorted(in_ci - in_manifest)}; only in the manifest: "
        f"{sorted(in_manifest - in_ci)}"
    )


def _workflow_text() -> str:
    return WORKFLOW.read_text(encoding="utf-8")


def test_tool_pins_match_ci_and_pre_commit():
    text = _workflow_text()
    assert f"GITLEAKS_VERSION: {MANIFEST.tools['gitleaks']}" in text
    assert f"node-version: {MANIFEST.tools['node']}" in text
    assert f"playwright-core@{MANIFEST.tools['playwright_core']}" in text
    assert f"rev: v{MANIFEST.tools['gitleaks']}" in PRE_COMMIT.read_text(encoding="utf-8")


def test_pre_push_hook_runs_the_whole_check():
    hooks = [h for repo in yaml.safe_load(PRE_COMMIT.read_text(encoding="utf-8"))["repos"] for h in repo["hooks"]]
    pre_push = [h for h in hooks if "pre-push" in h.get("stages", [])]
    assert len(pre_push) == 1, "exactly one pre-push hook: the full check"
    entry = pre_push[0]["entry"]
    assert "scripts/test.py check" in entry
    for narrowing in ("--only", "--skip", "--changed", "--tier", "--fail-fast", " -- "):
        assert narrowing not in entry, f"the pre-push hook must run everything; {narrowing!r} narrows it"
    assert pre_push[0].get("always_run") is True


def test_steps_keep_ci_order_for_the_jobs_they_share():
    """Steps of one job keep the order they have in the workflow (lint first, coverage after both test tiers)."""
    names = [s.name for s in MANIFEST.steps]
    assert names.index("unit") < names.index("coverage") and names.index("ha") < names.index("coverage")
    lint = [s.name for s in MANIFEST.steps if s.ci_job == "lint"]
    assert lint == [
        "validate",
        "device-quirk-check",
        "ruff-check",
        "fix-markers-check",
        "ruff-format",
        "gitleaks",
        "i18n-node",
        "browser-node",
    ]


def test_tz_matrix_steps_are_the_pr_matrix():
    """Issue #1970: one local step per tz-matrix row, in the same order, with the same zones, unit and marks."""
    from tools import tz_unit_matrix

    steps = [s for s in MANIFEST.steps if s.ci_job == "tz-matrix"]
    assert [s.name for s in steps] == [f"tz-matrix-{i}" for i in range(1, len(tz_unit_matrix.PR_MATRIX) + 1)]
    for step, combo in zip(steps, tz_unit_matrix.PR_MATRIX, strict=True):
        assert (step.env["TZ"], step.env["CA_TEST_HA_TZ"], step.env["CA_TEST_TEMP_UNIT"]) == (
            combo.host_tz,
            combo.ha_tz,
            combo.unit,
        ), step.name
        assert [argv[2] for argv in step.commands] == ["unit", "ha"], step.name
        marks = "unit_sensitive or tz_sensitive" if combo.unit == "C" else "tz_sensitive"  # validate.yml's rows
        assert all(argv[3:] == ["-m", marks] for argv in step.commands), step.name
