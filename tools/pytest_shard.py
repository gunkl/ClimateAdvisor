"""Duration-balanced test slices for parallel CI jobs: ``--ca-shard K/N`` keeps the Kth of N slices of the collection.

Shared by both test tiers (``tests/conftest.py`` and ``tests_ha/conftest.py`` call these from their own hooks).
``scripts/test.py`` turns ``CA_UNIT_SHARD`` / ``CA_HA_SHARD`` into the option.

How tests are dealt (``plan_slices``). Measured times come from ``tools/test_durations.json`` (written by
``tools/test_durations.py`` from CI job logs: ``{"default": s, "durations": {nodeid: s}}``, slow tests only). A test
the file lists weighs its measured time; any other test weighs ``default`` (the mean of the unlisted tests when the
logs were read; the median of the listed times when the file has no ``default``; 1.0 when it has neither).

1. The measured tests that were collected, slowest first (ties: collection order), each go to the least-loaded slice
   (longest processing time first, LPT).
2. Every other test, in collection order, goes to the least-loaded slice.

Ties between slices go to the lowest slice. With no measured test collected (no file, an empty or unreadable file,
or a tier the file does not cover) every test weighs the same, step 2 alone runs, and it deals
test i to slice i % N: exactly the round-robin split this module made before the file existed. Collection order and
the file are the same in every process, so the N slices partition the tier exactly and every xdist worker of one
slice selects the same tests. A stale file only balances less well; it can never drop or duplicate a test.

Order inside a slice (``slice_order``): the slice's measured tests first, slowest first, then the rest in collection
order. CI runs xdist with ``--maxschedchunk 2``: by default xdist gives each worker an initial block of about a
sixteenth of the slice, so the slow tests would all land in the first worker's block and run one after another; with
2 at a time they spread over every worker and start at once instead of becoming the slice's tail.
Without ``--ca-shard`` nothing is reordered.

An option, not an environment variable: tests that start a nested pytest run (``test_promise_skip_guard``) inherit
the environment and would slice that run too.

Standard library and pytest only: imported by both tiers' environments.
"""

from __future__ import annotations

import heapq
import json
import statistics
from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest

DURATIONS_FILE = Path(__file__).resolve().parent / "test_durations.json"
FALLBACK_WEIGHT = 1.0


def add_shard_option(parser: pytest.Parser) -> None:
    parser.addoption("--ca-shard", default=None, metavar="K/N", help="run only the Kth of N duration-balanced slices")


def _shard(config: pytest.Config) -> tuple[int, int] | None:
    raw = (config.getoption("--ca-shard") or "").strip()
    if not raw:
        return None
    k, _, n = raw.partition("/")
    try:
        shard, total = int(k), int(n)
    except ValueError:
        shard, total = 0, 0
    if not 1 <= shard <= total:
        raise pytest.UsageError(f"--ca-shard must be K/N with 1 <= K <= N, got {raw!r}")
    return shard, total


def load_durations(path: Path = DURATIONS_FILE) -> tuple[dict[str, float], float]:
    """``(measured seconds per node id, default weight)``; a missing or malformed file gives ``({}, 1.0)``."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        raw = data.get("durations", {})
        durations = {str(k): float(v) for k, v in raw.items() if float(v) > 0}
        default = data.get("default")
        default = float(default) if default is not None else None
    except OSError, ValueError, TypeError, AttributeError:
        return {}, FALLBACK_WEIGHT
    if default is None or not default > 0:
        default = statistics.median(durations.values()) if durations else FALLBACK_WEIGHT
    return durations, default


def plan_slices(nodeids: Sequence[str], total: int, durations: Mapping[str, float], default: float) -> list[int]:
    """The 0-based slice of each test, in collection order (see the module docstring)."""
    loads = [(0.0, s) for s in range(total)]  # a heap of (load, slice): least loaded first, then lowest slice
    plan = [0] * len(nodeids)
    measured = sorted((i for i, n in enumerate(nodeids) if n in durations), key=lambda i: (-durations[nodeids[i]], i))
    rest = (i for i, n in enumerate(nodeids) if n not in durations)
    for i in [*measured, *rest]:
        load, s = heapq.heappop(loads)
        plan[i] = s
        heapq.heappush(loads, (load + durations.get(nodeids[i], default), s))
    return plan


def slice_order(nodeids: Sequence[str], durations: Mapping[str, float]) -> list[int]:
    """Indices of one slice's tests in run order: measured tests slowest first, then the rest in collection order."""
    measured = sorted((i for i, n in enumerate(nodeids) if n in durations), key=lambda i: (-durations[nodeids[i]], i))
    return [*measured, *(i for i, n in enumerate(nodeids) if n not in durations)]


def _names(config: pytest.Config, items: Sequence[pytest.Item]) -> list[str]:
    """The tests as the CI logs and the durations file name them: from the repository root. ``tests_ha`` runs with
    ``--rootdir=tests_ha``, so its node ids start inside that folder."""
    root, repo = config.rootpath.resolve(), DURATIONS_FILE.parent.parent
    prefix = f"{root.relative_to(repo).as_posix()}/" if root != repo and root.is_relative_to(repo) else ""
    return [prefix + item.nodeid for item in items]


def apply_shard(config: pytest.Config, items: list[pytest.Item], durations_file: Path = DURATIONS_FILE) -> None:
    """Keep only this slice's items, slowest measured first (call before any other reordering)."""
    if (spec := _shard(config)) is None:
        return
    shard, total = spec
    durations, default = load_durations(durations_file)
    plan = plan_slices(_names(config, items), total, durations, default)
    keep = [item for item, s in zip(items, plan, strict=True) if s == shard - 1]
    drop = [item for item, s in zip(items, plan, strict=True) if s != shard - 1]
    if drop:
        config.hook.pytest_deselected(items=drop)
    items[:] = [keep[i] for i in slice_order(_names(config, keep), durations)]
