"""Issue #1894: the nightly surfaces job (P8) runs in 4 seed shards, like generated-days (Issue #1740).

Occupant first: nothing here changes a house. P8 checks that what the dashboard, briefing and timeline say agrees with
what the engine did, over fresh generated days every night. On 2026-12-12 its single job hit the 60-minute cap (that
night's seeds were heavier; recent runs took 30-54 min), so the run said "cancelled" instead of judging the days. These
tests pin that the job is a 4-shard matrix over the seeds job's round-robin shards, that the 4 shards together judge
every seed exactly once, that each shard keeps its own 60-minute cap, that the shard step runs (and an empty shard
passes) outside Actions, and that the wiring around the job (ci-timing limits, report-failure) handles the new names.
"""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from tests.test_nightly_shards_1740 import _report, _run_seeds_step, _sig

_ROOT = Path(__file__).resolve().parent.parent
_NIGHTLY = yaml.safe_load((_ROOT / ".github/workflows/nightly.yml").read_text(encoding="utf-8"))
_JOBS = _NIGHTLY["jobs"]
_SHELL = pytest.mark.skipif(sys.platform == "win32", reason="runs the workflow's bash scripts")


def _p8_step() -> dict:
    return next(s for s in _JOBS["surfaces"]["steps"] if "surfaces_agree" in s.get("name", ""))


def test_surfaces_is_a_four_shard_matrix_with_a_cap_per_shard():
    job = _JOBS["surfaces"]
    assert job["name"] == "surfaces (shard ${{ matrix.shard }}/4)"
    assert job["strategy"]["matrix"]["shard"] == [1, 2, 3, 4]
    assert job["strategy"]["fail-fast"] is False  # one slow shard must not cancel the other three
    assert job["timeout-minutes"] == 60  # per shard: each takes roughly a quarter of the old 30-54 min
    assert job["needs"] == "seeds"
    assert job["permissions"] == {"contents": "read"}


def test_each_shard_takes_its_own_seeds_from_env_not_the_whole_list():
    step = _p8_step()
    assert step["env"]["SHARD_SEEDS"] == "${{ needs.seeds.outputs[format('shard_{0}', matrix.shard)] }}"
    assert step["env"]["SHARD"] == "${{ matrix.shard }}"
    # no expression is expanded into the script itself (inputs come from env, as in generated-days)
    assert "${{" not in step["run"]
    assert "outputs.list" not in step["run"]
    assert "--surfaces --generate 50" in step["run"] and "--seeds $SHARD_SEEDS" in step["run"]
    assert "shellcheck disable=SC2086" in step["run"]


def _run_p8_step(tmp_path: Path, shard: str, seeds: str) -> tuple[subprocess.CompletedProcess, list[str]]:
    """Run the shard step under bash with a fake ``uv`` that records its arguments."""
    bindir = tmp_path / "bin"
    bindir.mkdir(parents=True, exist_ok=True)
    calls = tmp_path / "uv_calls.txt"
    uv = bindir / "uv"
    uv.write_text(f'#!/usr/bin/env bash\nprintf "%s\\n" "$*" >> "{calls}"\n', encoding="utf-8")
    uv.chmod(uv.stat().st_mode | stat.S_IXUSR)
    env = {**os.environ, "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}", "SHARD": shard, "SHARD_SEEDS": seeds}
    proc = subprocess.run(["bash", "-e", "-c", _p8_step()["run"]], env=env, capture_output=True, text=True, check=False)
    return proc, calls.read_text(encoding="utf-8").splitlines() if calls.exists() else []


@_SHELL
def test_a_shard_runs_p8_on_exactly_its_seeds(tmp_path):
    proc, calls = _run_p8_step(tmp_path, "2", "48002 48006 48010")
    assert proc.returncode == 0, proc.stderr
    assert len(calls) == 1
    args = calls[0].split()
    assert args[args.index("--seeds") + 1 :] == ["48002", "48006", "48010"]
    assert "--surfaces" in args and args[args.index("--generate") + 1] == "50"


@_SHELL
def test_an_empty_shard_passes_and_runs_nothing(tmp_path):
    proc, calls = _run_p8_step(tmp_path, "4", "")
    assert proc.returncode == 0
    assert calls == []
    assert "nothing to run here" in proc.stdout


@_SHELL
@pytest.mark.parametrize("count", ["1", "5", "12", "13"])
def test_the_four_surfaces_shards_judge_every_seed_exactly_once(tmp_path, count):
    out = _run_seeds_step(tmp_path, count)
    judged: list[str] = []
    for k in (1, 2, 3, 4):
        _proc, calls = _run_p8_step(tmp_path / f"s{k}", str(k), out[f"shard_{k}"])
        for call in calls:
            args = call.split()
            judged += args[args.index("--seeds") + 1 :]
    assert sorted(judged) == sorted(out["list"].split())
    assert len(judged) == len(set(judged))
    # shard 1 always has a seed (at least one is picked), so the goldens are always judged by some shard
    assert out["shard_1"]


def test_ci_timing_limits_use_the_shard_key():
    step = next(s for s in _JOBS["ci-timing"]["steps"] if "ci_job_times.sh" in s.get("run", ""))
    limits = dict(line.strip().split("=") for line in step["env"]["LIMITS"].splitlines() if line.strip())
    assert limits.get("surfaces (shard */4)") == "60"
    assert "surfaces" not in limits  # the plain name no longer matches any job


def test_jobs_that_need_surfaces_still_read_its_overall_result():
    for job_id in ("report-failure", "ci-timing", "close-resolved"):
        assert "surfaces" in _JOBS[job_id]["needs"], job_id
    assert _JOBS["report-failure"]["steps"][0]["env"]["SURFACES"] == "${{ needs.surfaces.result }}"
    assert "needs.surfaces.result == 'success'" in _JOBS["close-resolved"]["if"]


@_SHELL
def test_a_timed_out_surfaces_shard_is_a_timeout_and_shares_the_unsharded_signature(tmp_path):
    text = _report(tmp_path / "a", [(51, "surfaces (shard 2/4)", "cancelled", 3605)], SURFACES="cancelled")
    assert "`surfaces (shard 2/4)` timed out or was cancelled after 1h 0m 5s" in text
    assert "Nightly failure" in text and ": surfaces (timed out)" in text
    assert "surfaces=cancelled" in text  # close-resolved reads the job from this line
    shard3 = _sig(_report(tmp_path / "b", [(52, "surfaces (shard 3/4)", "cancelled", 3700)], SURFACES="cancelled"))
    unsharded = _sig(_report(tmp_path / "c", [(53, "surfaces", "cancelled", 3600)], SURFACES="cancelled"))
    # every shard's timeout, and the old one-job timeout (#1894), are one issue
    assert _sig(text) == shard3 == unsharded
