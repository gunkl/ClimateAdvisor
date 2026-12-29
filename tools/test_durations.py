"""Build ``tools/test_durations.json``, the measured test times ``tools/pytest_shard.py`` balances CI slices with.

Reads both tiers' GitHub Actions job logs (``unit (K/N)`` and ``ha-real (K/N)``): each line starts with an ISO
timestamp, and the verbose xdist result lines look like ``2026-12-17T03:32:39.8195572Z [gw3] [  0%] PASSED
tests/test_x.py::test_y``. A test's time is the gap between its result line and the previous result line of the same
worker (the first result of each worker counts from the ``4 workers [N items]`` line), so it includes setup and
teardown and the coverage overhead of a CI slice: the numbers are for balancing slices, not for profiling. Times are
averaged over every log a test appears in.

Only tests at or above ``--min-seconds`` (default 2 s) are stored, rounded to 0.1 s and sorted by node id, so the
file stays small and its diffs readable. ``default`` is the mean time of every other test, the weight the slicer
gives a test the file does not list.

    python tools/test_durations.py LOG [LOG ...]               # from downloaded job logs
    python tools/test_durations.py --from-ci 3                 # jobs of the last 3 successful validate.yml runs
    python tools/test_durations.py --from-ci 3 --branch main --out tools/test_durations.json

``--from-ci`` uses ``gh api`` (REST), so ``gh`` must be signed in. Refresh the file when the slow tests change; a
stale file still partitions the tier exactly, it only balances it less well.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections import defaultdict
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path

DEFAULT_OUT = Path(__file__).resolve().parent / "test_durations.json"
DEFAULT_MIN_SECONDS = 2.0

_TS = r"(?P<ts>\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?)Z"
_RESULT = re.compile(
    _TS + r" \[(?P<worker>gw\d+)\] \[\s*\d+%\] (?:PASSED|FAILED|SKIPPED|XFAIL|XPASS|ERROR) (?P<nodeid>\S.*?)\s*$"
)
_START = re.compile(_TS + r" \d+ workers? \[\d+ items?\]")


def _when(ts: str) -> datetime:
    whole, _, frac = ts.partition(".")
    return datetime.fromisoformat(f"{whole}.{(frac or '0')[:6]:0<6}")


def parse_log(lines: Iterable[str]) -> dict[str, float]:
    """Seconds per node id from one job log (a test reported twice, e.g. PASSED then a teardown ERROR, sums)."""
    start: datetime | None = None
    last: dict[str, datetime] = {}
    out: dict[str, float] = defaultdict(float)
    for raw in lines:
        line = raw.lstrip("\ufeff").rstrip("\r\n")
        if m := _START.match(line):
            start, last = _when(m["ts"]), {}
            continue
        if not (m := _RESULT.match(line)):
            continue
        now = _when(m["ts"])
        before = last.get(m["worker"], start)
        last[m["worker"]] = now
        if before is not None:
            out[m["nodeid"]] += max(0.0, (now - before).total_seconds())
    return dict(out)


def build(per_log: Iterable[dict[str, float]], min_seconds: float = DEFAULT_MIN_SECONDS) -> dict:
    """Average each test over the logs it appears in; keep the slow ones, the mean of the rest as ``default``."""
    seen: dict[str, list[float]] = defaultdict(list)
    for durations in per_log:
        for nodeid, seconds in durations.items():
            seen[nodeid].append(seconds)
    mean = {nodeid: sum(v) / len(v) for nodeid, v in seen.items()}
    slow = {nodeid: round(s, 1) for nodeid, s in sorted(mean.items()) if s >= min_seconds}
    rest = [s for nodeid, s in mean.items() if nodeid not in slow]
    default = round(sum(rest) / len(rest), 3) if rest else None
    return {"default": default, "durations": slow} if default is not None else {"durations": slow}


def _gh_json(path: str) -> dict:
    return json.loads(subprocess.run(["gh", "api", path], check=True, capture_output=True, text=True).stdout)


def _origin_repo() -> str:
    url = subprocess.run(
        ["git", "remote", "get-url", "origin"], check=True, capture_output=True, text=True
    ).stdout.strip()
    m = re.search(r"github\.com[:/](?P<repo>[^/]+/[^/]+?)(?:\.git)?$", url)
    if not m:
        raise SystemExit(f"cannot tell the GitHub repository from origin {url!r}; pass --repo OWNER/NAME")
    return m["repo"]


def fetch_ci_logs(repo: str, runs: int, branch: str | None) -> list[list[str]]:
    """The ``unit (K/N)`` and ``ha-real (K/N)`` job logs of the last ``runs`` successful validate.yml runs."""
    query = f"status=success&per_page={runs}" + (f"&branch={branch}" if branch else "")
    listing = _gh_json(f"repos/{repo}/actions/workflows/validate.yml/runs?{query}")
    logs: list[list[str]] = []
    for run in listing.get("workflow_runs", [])[:runs]:
        jobs = _gh_json(f"repos/{repo}/actions/runs/{run['id']}/jobs?per_page=100").get("jobs", [])
        for job in jobs:
            if job.get("name", "").startswith(("unit (", "ha-real (")) and job.get("conclusion") == "success":
                text = subprocess.run(
                    ["gh", "api", f"repos/{repo}/actions/jobs/{job['id']}/logs"],
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout
                print(f"run {run['id']}: {job['name']}", file=sys.stderr)
                logs.append(text.splitlines())
    return logs


def render(data: dict) -> str:
    return json.dumps(data, indent=1, sort_keys=False) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("logs", nargs="*", type=Path, help="downloaded job logs")
    parser.add_argument("--from-ci", type=int, metavar="N", help="also read the jobs of the last N successful runs")
    parser.add_argument("--branch", help="with --from-ci: only runs on this branch")
    parser.add_argument("--repo", help="with --from-ci: OWNER/NAME (default: the origin remote)")
    parser.add_argument("--min-seconds", type=float, default=DEFAULT_MIN_SECONDS, help="store tests at least this slow")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help="file to write (- for stdout)")
    args = parser.parse_args(argv)
    if not args.logs and not args.from_ci:
        parser.error("give job logs, --from-ci N, or both")

    per_log = [parse_log(path.read_text(encoding="utf-8", errors="replace").splitlines()) for path in args.logs]
    if args.from_ci:
        per_log += [parse_log(lines) for lines in fetch_ci_logs(args.repo or _origin_repo(), args.from_ci, args.branch)]
    per_log = [d for d in per_log if d]
    if not per_log:
        print("no xdist result lines found in the logs", file=sys.stderr)
        return 1
    data = build(per_log, args.min_seconds)
    text = render(data)
    if str(args.out) == "-":
        sys.stdout.write(text)
    else:
        args.out.write_text(text, encoding="utf-8")
        print(f"{args.out}: {len(data['durations'])} tests from {len(per_log)} logs", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
