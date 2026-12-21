#!/usr/bin/env python3
"""Run the weekly mutation plan locally, the way the CI workflow does (Issue #1972).

    python tools/mutation_run.py [--date YYYY-MM-DD] [--module classifier|automation|all] [--slice auto|N|all]
                                 [--job ID] [--out-dir DIR] [--no-check]

For each job of the plan (``tools/mutation_plan.py``) it runs ``mutmut run`` on that job's mutant globs, collects the
outcome (``tools/mutation_ratchet.py collect``) and finally runs ``check``. A small run for a first try::

    python tools/mutation_run.py --module classifier

mutmut needs ``os.fork``, so this runs on Linux: in CI, or locally in the dev container
(``py -3 scripts/devenv.py run -- python tools/mutation_run.py --module classifier``). It stops with a pointer on
native Windows. Install the tool with ``uv sync --locked --only-group mutation`` (dependency group ``mutation``:
the unit-test dependencies plus mutmut). Reads ``setup.cfg`` ``[mutmut]`` for what to mutate and how.

Each job is a fresh result file ``<out-dir>/mutation-result-<job>.json``; ``mutants/`` keeps mutmut's cache, so a
second run of the same job only re-runs what changed.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from datetime import date
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "tools"))

import mutation_plan  # noqa: E402


def mutmut_cmd() -> list[str]:
    exe = shutil.which("mutmut")
    return [exe] if exe else [sys.executable, "-m", "mutmut"]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--date", type=date.fromisoformat, default=None)
    parser.add_argument("--module", choices=("classifier", "automation", "all"), default="all")
    parser.add_argument("--slice", default="auto")
    parser.add_argument("--job", help="run only this job of the plan (e.g. classifier, automation-s03)")
    parser.add_argument("--out-dir", type=Path, default=REPO / "mutation-plan")
    parser.add_argument(
        "--max-children", type=int, default=2, help="mutants run at once (each is a fork of a ~2 GB parent)"
    )
    parser.add_argument("--no-check", action="store_true", help="skip the final floors/waivers check")
    args = parser.parse_args(argv)

    if os.name == "nt":
        print(
            "mutmut cannot run on native Windows. Use the dev container: "
            "py -3 scripts/devenv.py run -- python tools/mutation_run.py " + " ".join(argv or sys.argv[1:]),
            file=sys.stderr,
        )
        return 2

    today = args.date or date.today()
    modules = ("classifier", "automation") if args.module == "all" else (args.module,)
    jobs = mutation_plan.build_plan(today, modules=modules, slice_choice=args.slice)
    if args.job:
        jobs = [j for j in jobs if j.id == args.job]
        if not jobs:
            print(f"no job {args.job!r} in this plan", file=sys.stderr)
            return 2
    mutation_plan.write_plan(jobs, args.out_dir, today)
    print(mutation_plan.describe(jobs, today))

    results: list[Path] = []
    for job in jobs:
        patterns = [p for p in (args.out_dir / f"{job.id}.patterns").read_text(encoding="utf-8").splitlines() if p]
        print(f"\n=== {job.id}: {len(patterns)} functions ===", flush=True)
        # mutmut exits non-zero when nothing matches; a job with no function has nothing to run
        if not patterns:
            continue
        # only this job's module is mutated (generating automation.py's mutants takes minutes and gigabytes)
        original = mutation_plan.configure((job.module.removesuffix(".py"),))
        # ... and only this job's functions: the rest of automation.py is switched off in the working copy
        source_path = REPO / mutation_plan.MODULES[job.module.removesuffix(".py")]
        source = mutation_plan.prepare(job.id, args.out_dir / "plan.json")
        try:
            proc = subprocess.run(
                [*mutmut_cmd(), "run", "--max-children", str(args.max_children), *patterns], cwd=REPO, check=False
            )
        finally:
            (REPO / "setup.cfg").write_text(original, encoding="utf-8")
            source_path.write_text(source, encoding="utf-8")
        if proc.returncode != 0:
            print(f"mutmut run exited {proc.returncode} for {job.id}", file=sys.stderr)
            return proc.returncode
        out = args.out_dir / f"mutation-result-{job.id}.json"
        subprocess.run(
            [
                sys.executable,
                str(REPO / "tools" / "mutation_ratchet.py"),
                "collect",
                "--plan",
                str(args.out_dir / "plan.json"),
                "--job",
                job.id,
                "--out",
                str(out),
            ],
            cwd=REPO,
            check=True,
        )
        results.append(out)
    if args.no_check or not results:
        return 0
    return subprocess.run(
        [sys.executable, str(REPO / "tools" / "mutation_ratchet.py"), "check", *map(str, results)],
        cwd=REPO,
        check=False,
    ).returncode


if __name__ == "__main__":
    sys.exit(main())
