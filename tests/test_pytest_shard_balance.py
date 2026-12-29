"""CI test slices (``tools/pytest_shard.py``) balanced by measured times (``tools/test_durations.py``).

The slices must partition the tier exactly whatever the durations file holds, fall back to the old round-robin split
(test i to slice i % N) when it holds nothing usable, spread the slow tests by longest-first, and start each slice's
slowest tests first. The workflow's unit matrix, job name, slice option and time limits must agree on the count.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from tools.pytest_shard import DURATIONS_FILE, apply_shard, load_durations, plan_slices, slice_order
from tools.test_durations import build, main, parse_log

ROOT = Path(__file__).resolve().parent.parent


class _Config:
    rootpath = DURATIONS_FILE.parent.parent

    def __init__(self, spec: str | None):
        self.spec = spec
        self.deselected: list = []
        self.hook = SimpleNamespace(pytest_deselected=lambda items: self.deselected.extend(items))

    def getoption(self, name: str):
        assert name == "--ca-shard"
        return self.spec


def _items(n: int) -> list[SimpleNamespace]:
    return [SimpleNamespace(nodeid=f"tests/test_m{i % 7}.py::test_{i}") for i in range(n)]


def _write(tmp_path: Path, data) -> Path:
    path = tmp_path / "durations.json"
    path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
    return path


def _slices(items, total: int, path: Path) -> list[list[str]]:
    out = []
    for k in range(1, total + 1):
        config, chosen = _Config(f"{k}/{total}"), list(items)
        apply_shard(config, chosen, path)
        assert {i.nodeid for i in chosen} | {i.nodeid for i in config.deselected} == {i.nodeid for i in items}
        out.append([i.nodeid for i in chosen])
    return out


# -- falling back to round-robin --


@pytest.mark.parametrize(("count", "total"), [(0, 3), (1, 4), (25, 4), (103, 10), (40, 1)])
def test_no_measured_test_deals_round_robin(count, total):
    ids = [f"t{i}" for i in range(count)]
    assert plan_slices(ids, total, {}, 1.0) == [i % total for i in range(count)]
    # equal measured weights are the same split
    assert plan_slices(ids, total, dict.fromkeys(ids, 3.0), 3.0) == [i % total for i in range(count)]


@pytest.mark.parametrize(
    "content",
    [None, "", "{not json", "[1, 2]", '{"durations": [1]}', '{"durations": {"a": "slow"}}', '{"default": "x"}'],
)
def test_a_missing_or_bad_file_falls_back_to_round_robin(tmp_path, content):
    path = tmp_path / "absent.json" if content is None else _write(tmp_path, content)
    assert load_durations(path) == ({}, 1.0)
    items = _items(23)
    for k, chosen in enumerate(_slices(items, 4, path), start=1):
        assert chosen == [i.nodeid for n, i in enumerate(items) if n % 4 == k - 1]


def test_a_file_for_another_tier_leaves_the_split_round_robin(tmp_path):
    path = _write(tmp_path, {"default": 0.1, "durations": {"tests/test_other.py::test_slow": 90.0}})
    items = _items(30)
    assert _slices(items, 4, path) == [[i.nodeid for n, i in enumerate(items) if n % 4 == k] for k in range(4)]


def test_the_default_weight_is_the_file_default_else_the_median_else_one(tmp_path):
    assert load_durations(_write(tmp_path, {"default": 0.2, "durations": {"a": 4.0}})) == ({"a": 4.0}, 0.2)
    assert load_durations(_write(tmp_path, {"durations": {"a": 4.0, "b": 2.0, "c": 9.0}}))[1] == 4.0
    assert load_durations(_write(tmp_path, {"durations": {}})) == ({}, 1.0)


# -- partition, balance, order --


@pytest.mark.parametrize("total", [1, 3, 8, 10])
def test_the_slices_partition_the_collection_exactly(tmp_path, total):
    items = _items(97)
    measured = {items[i].nodeid: float(i % 11) + 0.5 for i in range(0, 97, 4)}
    path = _write(tmp_path, {"default": 0.1, "durations": measured})
    slices = _slices(items, total, path)
    flat = [n for s in slices for n in s]
    assert sorted(flat) == sorted(i.nodeid for i in items) and len(flat) == len(set(flat))


def test_longest_first_balances_a_skewed_set():
    ids = [f"t{i}" for i in range(48)]
    slow = {"t0": 100.0, "t4": 90.0, "t8": 80.0, "t12": 70.0, "t1": 60.0}  # round-robin puts four on slice 0
    weight = {n: slow.get(n, 1.0) for n in ids}

    def loads(plan):
        out = [0.0] * 4
        for n, s in zip(ids, plan, strict=True):
            out[s] += weight[n]
        return out

    round_robin = loads([i % 4 for i in range(48)])
    balanced = loads(plan_slices(ids, 4, slow, 1.0))
    assert max(round_robin) - min(round_robin) > 250
    assert max(balanced) == 130.0 and max(balanced) - min(balanced) < 30  # 70 + 60 is the best four bins can do
    assert sorted(plan_slices(ids, 4, slow, 1.0)[int(n[1:])] for n in ("t0", "t4", "t8", "t12")) == [0, 1, 2, 3]


def test_a_slice_runs_its_slowest_tests_first_then_collection_order(tmp_path):
    ids = [f"t{i}" for i in range(10)]
    durations = {"t7": 5.0, "t2": 9.0, "t5": 5.0}
    assert [ids[i] for i in slice_order(ids, durations)] == ["t2", "t5", "t7", "t0", "t1", "t3", "t4", "t6", "t8", "t9"]
    items = _items(40)
    path = _write(tmp_path, {"default": 0.1, "durations": {items[33].nodeid: 50.0, items[20].nodeid: 70.0}})
    first = _slices(items, 1, path)[0]
    assert first[:2] == [items[20].nodeid, items[33].nodeid]
    assert first[2:] == [i.nodeid for n, i in enumerate(items) if n not in (20, 33)]


def test_the_plan_is_deterministic_whatever_the_file_order(tmp_path):
    items = _items(60)
    measured = {items[i].nodeid: float(i % 5) for i in range(1, 60, 3)}
    forward = _write(tmp_path, {"default": 0.5, "durations": measured})
    first = _slices(items, 5, forward)
    backward = _write(tmp_path, {"default": 0.5, "durations": dict(reversed(list(measured.items())))})
    assert _slices(items, 5, backward) == first == _slices(items, 5, forward)


def test_no_option_leaves_the_collection_alone():
    items, config = _items(12), _Config(None)
    before = list(items)
    apply_shard(config, items)
    assert items == before and config.deselected == []


@pytest.mark.parametrize("spec", ["0/4", "5/4", "x/4", "1/0", "4"])
def test_a_bad_option_is_a_usage_error(spec):
    with pytest.raises(pytest.UsageError):
        apply_shard(_Config(spec), _items(3))


# -- the committed file and the script that writes it --


def test_the_committed_file_is_usable_and_sorted():
    durations, default = load_durations(DURATIONS_FILE)
    assert durations and 0 < default < 1
    raw = json.loads(DURATIONS_FILE.read_text(encoding="utf-8"))
    assert list(raw["durations"]) == sorted(raw["durations"])
    # both tiers are dealt from this file (Issue #2134 added the real-HA tests: one slice ran into its time limit)
    assert all(n.startswith(("tests/", "tests_ha/")) and "::" in n for n in durations)
    assert any(n.startswith("tests_ha/") for n in durations)


_LOG = """\ufeff2026-12-17T03:32:00.0000000Z ============================= test session starts ==
2026-12-17T03:32:39.8000000Z 2 workers [4 items]
2026-12-17T03:32:39.8137139Z tests/test_a.py::test_one
2026-12-17T03:32:40.8000000Z [gw0] [ 25%] PASSED tests/test_a.py::test_one
2026-12-17T03:32:42.3000000Z [gw1] [ 50%] SKIPPED tests/test_a.py::test_two[x y]
2026-12-17T03:32:45.8000000Z [gw0] [ 75%] FAILED tests/test_b.py::TestC::test_three
2026-12-17T03:32:46.3000000Z [gw1] [100%] PASSED tests/test_b.py::test_four
2026-12-17T03:32:46.4000000Z [gw1] [100%] ERROR tests/test_b.py::test_four
2026-12-17T03:32:47.0000000Z tests/test_a.py::test_one PASSED  [ 25%]
"""


def test_the_log_parser_times_each_test_from_its_workers_previous_result():
    got = parse_log(_LOG.splitlines())
    assert got == pytest.approx(
        {
            "tests/test_a.py::test_one": 1.0,
            "tests/test_a.py::test_two[x y]": 2.5,
            "tests/test_b.py::TestC::test_three": 5.0,
            "tests/test_b.py::test_four": 4.1,  # PASSED then a teardown ERROR: both gaps
        }
    )


def test_build_averages_over_logs_and_keeps_only_slow_tests():
    data = build([{"a": 3.0, "b": 0.1, "c": 1.9}, {"a": 5.0, "b": 0.3}], min_seconds=2.0)
    assert data == {"default": pytest.approx(1.05), "durations": {"a": 4.0}}
    assert build([{"a": 3.0}]) == {"durations": {"a": 3.0}}


def test_the_script_writes_the_file_from_logs(tmp_path):
    log = tmp_path / "run.1.log"
    log.write_text(_LOG, encoding="utf-8")
    out = tmp_path / "durations.json"
    assert main([str(log), "--out", str(out)]) == 0
    assert json.loads(out.read_text(encoding="utf-8")) == {
        "default": 1.0,
        "durations": {
            "tests/test_a.py::test_two[x y]": 2.5,
            "tests/test_b.py::TestC::test_three": 5.0,
            "tests/test_b.py::test_four": 4.1,
        },
    }
    empty = tmp_path / "empty.log"
    empty.write_text("nothing here\n", encoding="utf-8")
    assert main([str(empty), "--out", str(out)]) == 1


# -- the workflow --


def test_the_unit_matrix_job_name_option_and_limits_agree():
    text = (ROOT / ".github/workflows/validate.yml").read_text(encoding="utf-8")
    unit = yaml.safe_load(text)["jobs"]["unit"]
    shards = unit["strategy"]["matrix"]["shard"]
    total = len(shards)
    assert shards == list(range(1, total + 1))
    assert unit["name"] == f"unit (${{{{ matrix.shard }}}}/{total})"
    run = next(s for s in unit["steps"] if s.get("env", {}).get("CA_UNIT_SHARD"))
    assert run["env"]["CA_UNIT_SHARD"] == f"${{{{ matrix.shard }}}}/{total}"
    assert run["name"].endswith(f"of {total})")
    limits = re.findall(r"^\s*unit \(\*/(\d+)\)=", text, flags=re.M)
    assert limits and set(limits) == {str(total)}


@pytest.mark.parametrize(("folder", "prefix"), [("", ""), ("tests_ha", "tests_ha/")])
def test_a_tier_run_from_its_own_folder_is_found_in_the_file(folder, prefix):
    """Issue #2134: ``tests_ha`` runs with ``--rootdir=tests_ha``; unmatched names fell back to a split by count."""
    from types import SimpleNamespace

    from tools.pytest_shard import _names

    config = SimpleNamespace(rootpath=DURATIONS_FILE.parent.parent / folder)
    assert _names(config, [SimpleNamespace(nodeid="test_x.py::test_y")]) == [f"{prefix}test_x.py::test_y"]


def test_both_tiers_deal_the_slow_tests_two_at_a_time():
    """A slice runs its slow tests first; in xdist's default blocks one worker gets them all (90-130 s of tail)."""
    text = (DURATIONS_FILE.parent.parent / ".github/workflows/validate.yml").read_text(encoding="utf-8")
    for tier in ("unit", "ha"):
        sliced = [line for line in text.splitlines() if f"scripts/test.py {tier} " in line and "--cov=" in line]
        assert sliced and all("--maxschedchunk 2" in line for line in sliced), tier
