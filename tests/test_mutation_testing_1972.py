"""Issue #1972: weekly mutation testing of the engine and classifier.py (tools/mutation_plan.py, _ratchet.py).

Occupant view: none directly. Line coverage shows the decision code ran; a mutation run shows whether the tests
would FAIL if a decision in it were wrong (a `<` made `<=`, a constant nudged). These tests pin the parts that run
without mutmut: which functions a week covers (every function within a fixed number of weeks, changed ones first),
the catch-rate floors and their report-first switch, and the waiver ledger for equivalent mutants (a stale waiver
fails). Running mutmut itself needs Linux; the workflow and tools/mutation_run.py do that.
"""

from __future__ import annotations

import ast
import configparser
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"ca_{name}", REPO / "tools" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[f"ca_{name}"] = mod
    spec.loader.exec_module(mod)
    return mod


plan = _load("mutation_plan")
ratchet = _load("mutation_ratchet")

SEP = "ǁ"
MOD = "custom_components.climate_advisor.automation"

SOURCE = """
def helper(a):
    return a + 1


class Engine:
    @staticmethod
    def deco(x):
        return x

    def method(self):
        def inner():
            return 1
        return inner()

    async def amethod(self):
        return 2

    def __new__(cls):
        return object.__new__(cls)

    class Inner:
        def deep(self):
            return 3
"""


# ───────────────────────────────────────────────────────────────────────────── enumerating functions
def test_functions_are_named_the_way_mutmut_names_them():
    funcs = {f.qualname: f for f in plan.enumerate_functions(SOURCE)}
    assert set(funcs) == {"helper", "Engine.deco", "Engine.method", "Engine.amethod", "Engine.Inner.deep"}
    assert funcs["helper"].mangled == "x_helper"
    assert funcs["Engine.method"].mangled == f"x{SEP}Engine{SEP}method"
    assert funcs["Engine.Inner.deep"].mangled == f"x{SEP}Engine.Inner{SEP}deep"  # nested class: joined with a dot
    # a nested function belongs to its outer function, and mutmut never mutates __new__
    assert "inner" not in {f.qualname for f in funcs.values()} and "Engine.__new__" not in funcs


def test_a_decorator_belongs_to_its_function_and_the_pattern_selects_every_mutant():
    deco = next(f for f in plan.enumerate_functions(SOURCE) if f.qualname == "Engine.deco")
    assert SOURCE.splitlines()[deco.start - 1].strip() == "@staticmethod"
    assert plan.pattern_for("custom_components/climate_advisor/automation.py", deco) == (
        f"{MOD}.x{SEP}Engine{SEP}deco__mutmut_*"
    )


# ───────────────────────────────────────────────────────────────────────────── the rotation
def test_a_functions_slice_depends_only_on_its_name():
    base = {f.qualname: plan.slice_of(f) for f in plan.enumerate_functions(SOURCE)}
    grown = SOURCE + "\n\ndef another():\n    return 0\n"
    after = {f.qualname: plan.slice_of(f) for f in plan.enumerate_functions(grown)}
    assert all(after[q] == s for q, s in base.items())
    assert all(0 <= s < plan.ROTATION_SLICES for s in after.values())


def test_every_slice_runs_within_one_rotation_of_weeks():
    monday = date(2026, 12, 21)
    weeks = [plan.week_slices(monday + timedelta(weeks=n)) for n in range(plan.ROTATION_WEEKS)]
    assert all(len(w) == plan.SLICES_PER_RUN for w in weeks)
    assert sorted({s for w in weeks for s in w}) == list(range(plan.ROTATION_SLICES))  # a rotation covers every slice
    # the whole week gets the same slices, the next week the next ones
    assert {tuple(plan.week_slices(monday + timedelta(days=d))) for d in range(7)} == {tuple(weeks[0])}
    assert not set(weeks[0]) & set(weeks[1])
    assert plan.week_slices(monday + timedelta(weeks=plan.ROTATION_WEEKS * plan.ROTATION_SLICES)) == weeks[0]


def test_the_rotation_is_about_ten_weeks_and_its_arithmetic_is_what_the_docstring_says():
    assert plan.ROTATION_WEEKS == -(-plan.ROTATION_SLICES // plan.SLICES_PER_RUN) == 10
    assert plan.ROTATION_JOB_CAP == 1000 and plan.CHANGED_WEIGHT_CAP == plan.ROTATION_JOB_CAP
    doc = plan.__doc__
    assert "238 minutes" in doc and "10 weeks" in doc and "74 slices" in doc
    # 1,000 lines x 1.3 mutants per line x 11 s per mutant, one child process, fits the 300-minute job limit
    assert 1000 * 1.3 * 11 / 60 < 300


def test_a_small_slice_count_runs_each_slice_once_per_week():
    assert plan.week_slices(date(2026, 12, 21), slices=3, per_run=8) == [0, 1, 2]


def test_the_real_engine_is_split_into_balanced_nonempty_slices_that_cover_every_function():
    rows = plan.rotation_table()
    funcs = plan.module_functions("automation")
    assert sum(r[1] for r in rows) == len(funcs) and len(funcs) > 400  # a partition: every function in one slice
    assert all(count > 0 for _, count, _ in rows)
    # sized to fit a job: every slice is about the cap or under it (a little headroom as the file grows; past that,
    # raise ROTATION_SLICES and re-measure the floors, as `python tools/mutation_plan.py rotation` says)
    assert max(r[2] for r in rows) <= plan.ROTATION_JOB_CAP * plan.ROTATION_CAP_HEADROOM, max(r[2] for r in rows)


# ───────────────────────────────────────────────────────────────────────────── changed functions
def test_changed_functions_are_compared_as_syntax_trees():
    base = "def a():\n    return 1\n\n\ndef b():\n    return 2\n"
    now = "# a comment shifts every line\ndef a():\n    return 1\n\n\ndef b():\n    return 3\n\n\ndef c():\n    pass\n"
    changed = plan.changed_functions(plan.enumerate_functions(now), [base])
    assert [f.qualname for f in changed] == ["b", "c"]  # a is only moved; b was edited; c is new


def test_a_function_that_only_moved_to_another_file_of_the_engine_is_not_changed():
    was = ["def a():\n    return 1\n\n\ndef b():\n    return 2\n", "def c():\n    return 3\n"]
    now = "def a():\n    return 1\n\n\ndef b():\n    return 9\n\n\ndef c():\n    return 3\n"
    assert [f.qualname for f in plan.changed_functions(plan.enumerate_functions(now), was)] == ["b"]


def test_with_no_history_nothing_is_reported_changed():
    assert plan.changed_functions(plan.enumerate_functions(SOURCE), []) == []


def _git(repo: Path, *args: str, when: str | None = None) -> None:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@t",
    }
    if when:
        env["GIT_AUTHOR_DATE"] = env["GIT_COMMITTER_DATE"] = when
    subprocess.run(["git", *args], cwd=repo, env=env, check=True, capture_output=True)


@pytest.fixture
def git_repo(tmp_path):
    pkg = tmp_path / plan.PACKAGE_DIR
    pkg.mkdir(parents=True)
    old = (
        "def keep():\n    return 1\n\n\ndef edit():\n    return 1\n\n\ndef big():\n"
        + "    x = 1\n" * 30
        + "    return x\n"
    )
    (pkg / "automation.py").write_text(old, encoding="utf-8")
    (pkg / "classifier.py").write_text("def classify():\n    return 1\n", encoding="utf-8")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "old", when="2026-12-01T12:00:00Z")
    new = old.replace("def edit():\n    return 1", "def edit():\n    return 2").replace("    x = 1\n", "    x = 2\n")
    new += "\n\ndef added():\n    return 9\n"
    (pkg / "automation.py").write_text(new, encoding="utf-8")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "recent", when="2026-12-19T12:00:00Z")
    return tmp_path


def test_the_plan_runs_classifier_in_full_this_weeks_slice_and_the_functions_changed_in_the_last_week(git_repo):
    today = date(2026, 12, 21)
    jobs = {j.id: j for j in plan.build_plan(today, repo=git_repo, slices=3)}
    assert set(jobs) == {"classifier", "automation-s00", "automation-s01", "automation-s02", "automation-changed"}
    assert jobs["classifier"].qualnames == ["classify"] and jobs["classifier"].kind == "full"
    changed = jobs["automation-changed"]
    assert sorted(changed.qualnames) == ["added", "big", "edit"]
    assert changed.patterns == sorted(changed.patterns, key=lambda p: changed.patterns.index(p))
    assert all(p.startswith(f"{MOD}.x_") and p.endswith("__mutmut_*") for p in changed.patterns)
    assert changed.unit == "automation.py" and jobs["classifier"].unit == "classifier.py"
    rotation = next(j for j in jobs.values() if j.kind == "rotation")
    assert rotation.unit == f"automation.py#{rotation.slice:02d}"


def test_a_function_that_moves_to_a_file_of_its_own_keeps_its_slice_and_is_mutated_there(git_repo):
    """The loss this guards against: moved code dropping out of the weekly run unseen."""
    pkg = git_repo / plan.PACKAGE_DIR
    today = date(2026, 12, 21)
    before = {q: j.slice for j in plan.build_plan(today, repo=git_repo, slices=3) for q in j.qualnames if j.slice}
    text = (pkg / "automation.py").read_text(encoding="utf-8")
    moved = "def keep():\n    return 1\n"
    (pkg / "automation.py").write_text(text.replace(moved, ""), encoding="utf-8")
    (pkg / "comfort_band.py").write_text(moved, encoding="utf-8")
    jobs = plan.build_plan(today, repo=git_repo, slices=3)
    assert {q: j.slice for j in jobs for q in j.qualnames if j.slice} == before
    (job,) = [j for j in jobs if "keep" in j.qualnames]  # in its slice alone: a move is not a change
    assert job.kind == "rotation" and job.files["comfort_band.py"] == ["x_keep"]
    assert f"{MOD.replace('automation', 'comfort_band')}.x_keep__mutmut_*" in job.patterns


def test_a_job_switches_off_the_functions_it_does_not_own_in_every_file_of_the_engine(tmp_path):
    pkg = tmp_path / plan.PACKAGE_DIR
    pkg.mkdir(parents=True)
    for path in plan.MODULES["automation"]:
        (tmp_path / path).write_text("def f():\n    return 1\n\n\ndef g():\n    return 1\n", encoding="utf-8")
    job = {"id": "j", "module": "automation.py", "files": {"automation.py": ["x_f"], "comfort_band.py": ["x_g"]}}
    (tmp_path / "plan.json").write_text(json.dumps({"jobs": [job]}), encoding="utf-8")
    originals = plan.prepare("j", tmp_path / "plan.json", tmp_path)
    off = {p.name: re.findall(r"def (\w)\(\):  # pragma: no mutate block", p.read_text("utf-8")) for p in originals}
    assert off == {Path(p).name: ["f", "g"] for p in plan.MODULES["automation"]} | {
        "automation.py": ["g"],
        "comfort_band.py": ["f"],
    }
    assert all("pragma" not in text for text in originals.values())


def test_every_part_of_the_engine_is_on_the_list_of_mutated_files():
    """A file split off from automation.py that is not on the list would drop out of the weekly run unseen."""
    listed = {Path(p).name for p in plan.MODULES["automation"]}
    parts = {
        p.name
        for p in (REPO / plan.PACKAGE_DIR).glob("*.py")
        if re.search(
            r"^class \w+\((?:EnginePart|EngineHost)\):|^class (?:EnginePart|EngineHost)\b", p.read_text("utf-8"), re.M
        )
    }
    assert parts <= listed, f"add to tools/mutation_tests.json and setup.cfg: {sorted(parts - listed)}"
    assert "automation.py" in listed and all((REPO / p).is_file() for p in plan.MODULES["automation"])


def test_changed_functions_over_the_cap_are_deferred_not_dropped_silently(git_repo):
    jobs = plan.build_plan(date(2026, 12, 21), repo=git_repo, slices=3, changed_cap=10)
    changed = next(j for j in jobs if j.kind == "changed")
    assert changed.qualnames == ["edit", "added"] or sorted(changed.qualnames) == ["added", "edit"]
    assert changed.deferred == ["big"]


def test_with_nothing_changed_there_is_no_changed_job(git_repo):
    jobs = plan.build_plan(date(2026, 12, 21), repo=git_repo, slices=3, days=1)
    assert [j.kind for j in jobs if j.kind == "changed"] == []


def test_a_manual_slice_all_plans_every_slice_and_no_changed_job(git_repo):
    jobs = plan.build_plan(date(2026, 12, 21), repo=git_repo, slice_choice="all", slices=3)
    assert [j.id for j in jobs if j.kind == "rotation"] == ["automation-s00", "automation-s01", "automation-s02"]
    assert not [j for j in jobs if j.kind == "changed"]
    with pytest.raises(ValueError):
        plan.build_plan(date(2026, 12, 21), repo=git_repo, slice_choice="9", slices=3)


def test_plan_files_and_matrix(git_repo, tmp_path):
    jobs = plan.build_plan(date(2026, 12, 21), repo=git_repo, slices=3)
    out = tmp_path / "out"
    plan.write_plan(jobs, out, date(2026, 12, 21))
    data = json.loads((out / "plan.json").read_text(encoding="utf-8"))
    assert [j["id"] for j in data["jobs"]] == [j.id for j in jobs]
    assert (out / "classifier.patterns").read_text(encoding="utf-8").splitlines() == [
        f"{MOD.replace('automation', 'classifier')}.x_classify__mutmut_*"
    ]
    assert [m["job"] for m in plan.matrix_of(jobs)["include"]] == [j.id for j in jobs]


# ───────────────────────────────────────────────────────────────────────────── outcomes and rates
def _m(fn: str, n: int, code: int | None, module: str = "automation") -> object:
    name = f"custom_components.climate_advisor.{module}.x{SEP}Engine{SEP}{fn}__mutmut_{n}"
    return ratchet.Mutant(name, f"x{SEP}Engine{SEP}{fn}", ratchet.status_of(code), code)


def _r(mutants, *, kind="rotation", unit="automation.py#03", job="automation-s03", hashes=None, module="automation.py"):
    fns = sorted({m.function for m in mutants})
    return ratchet.Result(
        job, unit, module, kind, fns, hashes if hashes is not None else dict.fromkeys(fns, "h1"), mutants, slice=3
    )


def _floors(**kw):
    base = {
        "tolerance": 1.0,
        "enforce": True,
        "enforce_changed": False,
        "rotation_slices": 74,
        "units": {"automation.py#03": 90.0},
    }
    return ratchet.Floors(**{**base, **kw})


def test_exit_codes_map_to_outcomes_like_mutmut():
    assert [ratchet.status_of(c) for c in (0, 1, 3, 36, 33, 34, None, 77)] == [
        "survived",
        "caught",
        "caught",
        "caught",
        "no tests",
        "skipped",
        "not checked",
        "suspicious",
    ]


def test_catch_rate_counts_no_tests_against_and_leaves_skipped_and_waived_out():
    r = _r([_m("f", 1, 1), _m("f", 2, 1), _m("f", 3, 0), _m("f", 4, 33), _m("f", 5, 34)])
    assert r.rate() == pytest.approx(50.0)  # 2 caught of 4 counted; the skipped one is not counted
    assert r.rate({r.mutants[2].name}) == pytest.approx(2 / 3 * 100)


def test_a_drop_below_the_floor_only_reports_until_enforcement_is_on():
    r = _r([_m("f", i, 1) for i in range(8)] + [_m("f", 8, 0), _m("f", 9, 0)])  # 80%
    off = ratchet.evaluate([r], _floors(enforce=False), [])
    assert not off.errors and any("report only" in n for n in off.notes)
    on = ratchet.evaluate([r], _floors(), [])
    assert len(on.errors) == 1 and "80.0%" in on.errors[0] and "floor 90.0%" in on.errors[0]


def test_tolerance_absorbs_a_small_swing_and_a_new_unit_is_a_note():
    r = _r([_m("f", i, 1) for i in range(95)] + [_m("f", i + 95, 0) for i in range(5)])  # 95%
    assert not ratchet.evaluate([r], _floors(units={"automation.py#03": 95.5}), []).errors
    new = ratchet.evaluate([r], _floors(units={}), [])
    assert not new.errors and any("no floor yet" in n for n in new.notes)


def test_a_run_that_stopped_early_is_an_error_only_when_enforcing():
    r = _r([_m("f", 1, 1), _m("f", 2, None)])
    assert not ratchet.evaluate([r], _floors(enforce=False), []).errors
    assert any("never run" in e for e in ratchet.evaluate([r], _floors(), []).errors)


def test_a_surviving_mutant_in_a_changed_function_fails_when_enforcing_changed_and_a_waiver_clears_it():
    r = _r([_m("f", 1, 1), _m("f", 2, 0)], kind="changed", unit="automation.py", job="automation-changed")
    assert not ratchet.evaluate([r], _floors(), []).errors  # no rate floor for the changed job
    v = ratchet.evaluate([r], _floors(enforce_changed=True), [])
    assert len(v.errors) == 1 and "changed function" in v.errors[0] and "waive" in v.errors[0]
    w = ratchet.Waiver(r.mutants[1].name, "h1", "the guard is redundant: the caller already clamps", "2026-12-20")
    assert not ratchet.evaluate([r], _floors(enforce_changed=True), [w]).errors


# ───────────────────────────────────────────────────────────────────────────── the waiver ledger
def _waiver(mutant, digest="h1"):
    return ratchet.Waiver(mutant.name, digest, "equivalent: the clamp makes the sign irrelevant", "2026-12-20")


def test_a_waiver_for_a_surviving_mutant_with_the_same_function_hash_is_applied_and_leaves_the_rate():
    r = _r([_m("f", i, 1) for i in range(9)] + [_m("f", 9, 0)])  # 90% -> 100% once the survivor is waived
    v = ratchet.evaluate([r], _floors(units={"automation.py#03": 99.0}), [_waiver(r.mutants[9])])
    assert not v.errors and v.waived == {r.mutants[9].name}


def test_a_waiver_goes_stale_when_the_mutant_is_now_caught_or_its_function_changed_or_it_vanished():
    r = _r([_m("f", 1, 1), _m("f", 2, 0)])
    caught = ratchet.evaluate([r], _floors(), [_waiver(r.mutants[0])])
    assert any("tests now catch it" in e for e in caught.errors)
    changed = ratchet.evaluate([r], _floors(), [_waiver(r.mutants[1], digest="old")])
    assert any("changed since it was waived" in e for e in changed.errors)
    gone = ratchet.Waiver(_m("f", 99, 0).name, "h1", "x", "2026-12-20")  # the function ran but has no mutant 99
    assert any("no longer exists" in e for e in ratchet.evaluate([r], _floors(), [gone]).errors)


def test_a_waiver_for_a_function_outside_this_weeks_slice_is_not_judged_but_a_deleted_function_is():
    r = _r([_m("f", 1, 1)])
    other = ratchet.Waiver(_m("other", 1, 0).name, "h1", "reason", "2026-12-20")
    current = {"automation.py": {f"x{SEP}Engine{SEP}f", f"x{SEP}Engine{SEP}other"}}
    assert not ratchet.evaluate([r], _floors(), [other], current).errors
    assert any(
        "no longer exists" in e for e in ratchet.evaluate([r], _floors(), [other], {"automation.py": set()}).errors
    )


def test_the_waiver_ledger_rejects_a_malformed_entry(tmp_path):
    path = tmp_path / "w.json"
    good = {"mutant": _m("f", 1, 0).name, "function_hash": "abc", "reason": "equivalent", "added": "2026-12-20"}

    def load(entries):
        path.write_text(json.dumps({"entries": entries}), encoding="utf-8")
        return ratchet.load_waivers(path)

    assert len(load([good])) == 1
    for bad in (
        [{**good, "reason": " "}],  # a waiver without a reason is not a waiver
        [{**good, "mutant": "pkg.mod.f"}],  # not a mutmut name
        [{**good, "added": "yesterday"}],
        [good, good],  # one mutant, one waiver
        ["text"],
    ):
        with pytest.raises((ValueError, TypeError)):
            load(bad)


# ───────────────────────────────────────────────────────────────────────────── floors: update, enable, slices
def test_update_raises_floors_never_lowers_adds_units_and_ignores_incomplete_and_changed_runs():
    up = _r([_m("f", i, 1) for i in range(97)] + [_m("f", i + 97, 0) for i in range(3)])  # 97%
    new_unit = _r([_m("f", 1, 1)], unit="classifier.py", job="classifier", module="classifier.py", kind="full")
    low = _r([_m("f", 1, 1), _m("f", 2, 0)], unit="automation.py#04", job="automation-s04")  # 50% < its 60 floor
    partial = _r([_m("f", 1, 1), _m("f", 2, None)], unit="automation.py#05", job="automation-s05")
    changed = _r([_m("f", 1, 1)], kind="changed", unit="automation.py", job="automation-changed")
    floors = _floors(enforce=False, units={"automation.py#03": 90.0, "automation.py#04": 60.0})
    out, changes = ratchet.update_floors([up, new_unit, low, partial, changed], floors, [])
    assert out.units == {"automation.py#03": 97.0, "automation.py#04": 60.0, "classifier.py": 100.0}
    assert any("skipped" in c for c in changes) and not out.enforce


def test_enable_needs_a_floor_for_every_unit_and_a_changed_slice_count_fails(tmp_path):
    floors_path = tmp_path / "f.json"
    floors = _floors(enforce=False, rotation_slices=2, units={"classifier.py": 99.0, "automation.py#00": 90.0})
    ratchet.save_floors(floors, floors_path)
    args = ["--floors", floors_path, "--waivers", tmp_path / "none.json", "enable"]
    args = [str(a) for a in args]
    assert ratchet.main(args) == 1  # automation.py#01 has no floor yet
    floors.units["automation.py#01"] = 91.0
    ratchet.save_floors(floors, floors_path)
    assert ratchet.main(args) == 0 and ratchet.load_floors(floors_path).enforce
    assert ratchet.check_slice_count(12, floors) and not ratchet.check_slice_count(2, floors)


# ───────────────────────────────────────────────────────────────────────────── collecting, reporting, the command line
def _write_meta(root: Path, codes: dict[str, int | None], hashes: dict[str, str]) -> None:
    meta = root / plan.PACKAGE_DIR / "automation.py.meta"
    meta.parent.mkdir(parents=True)
    meta.write_text(json.dumps({"exit_code_by_key": codes, "hash_by_function_name": hashes}), encoding="utf-8")


def test_collect_reads_only_the_jobs_functions_from_mutmuts_meta_file(tmp_path):
    f, other = f"x{SEP}Engine{SEP}f", f"x{SEP}Engine{SEP}g"
    _write_meta(
        tmp_path,
        {
            f"{MOD}.{f}__mutmut_1": 1,
            f"{MOD}.{f}__mutmut_2": 0,
            f"{MOD}.{other}__mutmut_1": 1,
            f"{MOD}.{other}__mutmut_2": None,
        },
        {f: "aaa", other: "bbb"},
    )
    job = {
        "id": "automation-s03",
        "unit": "automation.py#03",
        "module": "automation.py",
        "kind": "rotation",
        "slice": 3,
        "functions": [f],
    }
    result = ratchet.collect({"jobs": [job]}, "automation-s03", tmp_path)
    assert [(m.status, m.function) for m in result.mutants] == [("caught", f), ("survived", f)]
    assert result.function_hashes == {f: "aaa"}
    again = ratchet.Result.from_json(json.loads(json.dumps(result.to_json())))
    assert again.mutants == result.mutants and again.unit == "automation.py#03"


def test_collect_reads_every_file_the_jobs_functions_are_in_and_keeps_equal_names_apart(tmp_path):
    band = MOD.replace("automation", "comfort_band")
    _write_meta(tmp_path, {f"{MOD}.x_f__mutmut_1": 1, f"{MOD}.x_g__mutmut_1": 0}, {"x_f": "aaa", "x_g": "no"})
    (tmp_path / plan.PACKAGE_DIR / "comfort_band.py.meta").write_text(
        json.dumps({"exit_code_by_key": {f"{band}.x_f__mutmut_1": 0}, "hash_by_function_name": {"x_f": "bbb"}}), "utf-8"
    )
    job = {
        "id": "automation-s03",
        "unit": "automation.py#03",
        "module": "automation.py",
        "kind": "rotation",
        "slice": 3,
        "functions": ["x_f", "x_f"],
        "files": {"automation.py": ["x_f"], "comfort_band.py": ["x_f"]},
    }
    result = ratchet.collect({"jobs": [job]}, "automation-s03", tmp_path)
    result = ratchet.Result.from_json(json.loads(json.dumps(result.to_json())))
    assert [(m.name, m.status) for m in result.mutants] == [
        (f"{MOD}.x_f__mutmut_1", "caught"),
        (f"{band}.x_f__mutmut_1", "survived"),
    ]
    survivor = result.mutants[1].name
    assert result.hash_of(survivor) == "bbb" and result.hash_of(result.mutants[0].name) == "aaa"
    waiver = ratchet.Waiver(survivor, "bbb", "equivalent: the clamp makes the sign irrelevant", "2026-12-20")
    assert ratchet.evaluate([result], _floors(units={}), [waiver]).waived == {survivor}
    gone = ratchet.Waiver(f"{band}.x_f__mutmut_9", "bbb", "x", "2026-12-20")
    assert any("no longer exists" in e for e in ratchet.evaluate([result], _floors(), [gone]).errors)
    text = ratchet.report_markdown([result], _floors(), ratchet.evaluate([result], _floors(), []))
    assert "`comfort_band.py` `x_f`: 1" in text


def test_the_report_groups_survivors_by_function_and_names_the_failures():
    r = _r([_m("f", 1, 1), _m("f", 2, 0), _m("f", 3, 0), _m("g", 1, 0)])
    v = ratchet.evaluate([r], _floors(), [])
    text = ratchet.report_markdown([r], _floors(), v)
    assert f"`automation.py` `x{SEP}Engine{SEP}f`: 2" in text and f"`x{SEP}Engine{SEP}g`: 1" in text
    assert text.index(f"x{SEP}Engine{SEP}f`: 2") < text.index(f"x{SEP}Engine{SEP}g`: 1")  # most survivors first
    assert "**FAIL**" in text and "25.0%" in text


def test_check_exits_nonzero_with_a_greppable_failure_line_only_when_enforcing(tmp_path, capsys):
    res = tmp_path / "r.json"
    res.write_text(json.dumps(_r([_m("f", 1, 1), _m("f", 2, 0)]).to_json()), encoding="utf-8")
    floors_path = tmp_path / "f.json"
    for enforce, code in ((False, 0), (True, 1)):
        ratchet.save_floors(_floors(enforce=enforce), floors_path)
        rc = ratchet.main(
            ["--floors", str(floors_path), "--waivers", str(tmp_path / "w.json"), "check", str(res), "--slices", "74"]
        )
        assert rc == code
    assert any(line.startswith(ratchet.FAIL_PREFIX + " ") for line in capsys.readouterr().out.splitlines())


def test_waive_records_the_function_hash_and_refuses_a_mutant_that_did_not_survive(tmp_path):
    r = _r([_m("f", 1, 1), _m("f", 2, 0)], hashes={f"x{SEP}Engine{SEP}f": "abc123"})
    res = tmp_path / "r.json"
    res.write_text(json.dumps(r.to_json()), encoding="utf-8")
    waivers = tmp_path / "w.json"
    base = ["--floors", str(tmp_path / "f.json"), "--waivers", str(waivers)]
    ratchet.save_floors(_floors(), tmp_path / "f.json")
    assert ratchet.main([*base, "waive", str(res), r.mutants[0].name, "--reason", "x"]) == 1
    assert ratchet.main([*base, "waive", str(res), r.mutants[1].name, "--reason", "equivalent: clamp"]) == 0
    (entry,) = ratchet.load_waivers(waivers)
    assert entry.mutant == r.mutants[1].name and entry.function_hash == "abc123" and entry.reason == "equivalent: clamp"


# ───────────────────────────────────────────────────────────────────────────── the committed wiring
def test_the_committed_floors_and_waivers_are_valid_and_match_the_rotation():
    floors = ratchet.load_floors()
    assert floors.rotation_slices == plan.ROTATION_SLICES  # report-first: enforcement starts off with no floors
    assert floors.enforce is False or set(floors.units) >= set(ratchet.expected_units(plan.ROTATION_SLICES))
    ratchet.load_waivers()  # parses and validates


def test_every_committed_waiver_names_a_function_that_still_exists():
    current = ratchet._current_functions()
    for w in ratchet.load_waivers():
        module = w.mutant.split(".")[2] + ".py"
        assert ratchet.function_of(w.mutant) in current[module], w.mutant


def test_mutmut_is_configured_to_mutate_exactly_the_engine_and_the_classifier_with_the_helpers_the_tests_need():
    cfg = configparser.ConfigParser()
    cfg.read(REPO / "setup.cfg", encoding="utf-8")
    section = cfg["mutmut"]
    only = section["only_mutate"].split()
    assert only == [*plan.MODULES["automation"], *plan.MODULES["classifier"]]
    assert all((REPO / p).is_file() for p in only)
    assert section["source_paths"].split() == [plan.PACKAGE_DIR]
    also = section["also_copy"].split()
    assert "tools" in also and "tests_ha" in also  # the stubs the unit tier installs; never the real-HA tier
    assert (REPO / "tools" / "sim_harness" / "ha_stubs.py").is_file()


def test_the_workflow_is_wired_to_the_plan_the_ratchet_and_the_failure_diagnosis():
    wf = yaml.safe_load((REPO / ".github/workflows/mutation.yml").read_text(encoding="utf-8"))
    assert set(wf["jobs"]) == {"plan", "mutate", "report", "report-failure"}
    triggers = wf[True]
    (cron,) = [c["cron"] for c in triggers["schedule"]]
    others = set()
    for path in (REPO / ".github/workflows").glob("*.yml"):
        if path.name != "mutation.yml":
            for c in (yaml.safe_load(path.read_text(encoding="utf-8")).get(True, {}) or {}).get("schedule", []):
                others.add(c["cron"])
    assert cron not in others and cron.split()[0:2] != ["17", "6"]
    assert {"module", "slice", "days"} <= set(triggers["workflow_dispatch"]["inputs"])
    mutate = wf["jobs"]["mutate"]
    assert mutate["timeout-minutes"] <= 330  # inside the hosted 360-minute limit, with headroom
    assert mutate["strategy"]["fail-fast"] is False and "fromJSON" in mutate["strategy"]["matrix"]
    text = (REPO / ".github/workflows/mutation.yml").read_text(encoding="utf-8")
    assert "tools/mutation_plan.py plan" in text and "mutation_ratchet.py check" in text and "mutmut run" in text
    assert (
        "nightly-failure" in text
        and "<!-- nightly-signature: $sig -->" in text
        and "<!-- nightly-run: $RUN_ID -->" in text
    )
    assert ratchet.FAIL_PREFIX in text  # the failure filer greps the verdict lines the ratchet prints


def test_a_timeout_files_no_issue_while_enforcement_is_off_and_the_filer_has_a_time_limit():
    wf = yaml.safe_load((REPO / ".github/workflows/mutation.yml").read_text(encoding="utf-8"))
    job = wf["jobs"]["report-failure"]
    assert job["timeout-minutes"] <= 15
    assert any("checkout" in str(step.get("uses", "")) for step in job["steps"])  # it reads tools/mutation_floors.json
    script = next(step["run"] for step in job["steps"] if "File (or update)" in step.get("name", ""))
    gate = script.index("jq -r '.enforce // false' tools/mutation_floors.json")
    assert gate < script.index("gh issue create") < len(script)
    early_exit = script[gate : script.index("gh issue list")]
    # only a cancelled/timed-out job, with enforcement off and nothing else failing, goes to the summary alone
    assert '"$enforce" != "true"' in early_exit and '"$hard_failures" -eq 0' in early_exit
    assert "-s timeouts.txt" in early_exit and "GITHUB_STEP_SUMMARY" in early_exit and "exit 0" in early_exit
    assert ratchet.load_floors().enforce is False  # report-first today, so today a timeout is a summary note


def test_the_slice_input_and_the_workflow_text_match_the_rotation_size():
    text = (REPO / ".github/workflows/mutation.yml").read_text(encoding="utf-8")
    assert f"0-{plan.ROTATION_SLICES - 1}" in text and f"{plan.ROTATION_SLICES} fixed slices" in text
    assert f"within {plan.ROTATION_WEEKS} weeks" in text and f"{plan.ROTATION_JOB_CAP:,} source lines" in text


def test_the_mutation_dependency_group_adds_mutmut_to_the_unit_test_group_and_is_locked():
    import tomllib

    pyproject = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    group = pyproject["dependency-groups"]["mutation"]
    assert {"include-group": "test"} in group and any(str(g).startswith("mutmut") for g in group)
    assert [{"group": "mutation"}, {"group": "test-ha"}] in pyproject["tool"]["uv"]["conflicts"]
    assert 'name = "mutmut"' in (REPO / "uv.lock").read_text(encoding="utf-8")


def test_configure_points_mutmut_at_one_module_and_keeps_the_rest_of_setup_cfg(tmp_path):
    cfg = tmp_path / "setup.cfg"
    cfg.write_text((REPO / "setup.cfg").read_text(encoding="utf-8"), encoding="utf-8")
    original = plan.configure(("classifier",), cfg)
    parser = configparser.ConfigParser()
    parser.read(cfg, encoding="utf-8")
    assert parser["mutmut"]["only_mutate"].split() == list(plan.MODULES["classifier"])
    assert parser["mutmut"]["also_copy"] and parser["mutmut"]["pytest_add_cli_args_stats_run"]  # the rest is intact
    assert original == (REPO / "setup.cfg").read_text(encoding="utf-8")


def _selection():
    spec = importlib.util.spec_from_file_location("ca_mutation_tests", REPO / "tools" / "mutation_tests.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_each_module_selects_the_test_files_that_import_it():
    sel = _selection()
    chosen = {p.name for p in sel.select("classifier")[0]}
    assert "test_classifier.py" in chosen
    assert chosen < {p.name for p in (REPO / "tests").glob("test_*.py")}
    assert len(chosen) < 0.25 * len(list((REPO / "tests").glob("test_*.py")))


def test_no_selected_file_is_one_that_the_config_excludes():
    sel = _selection()
    config = sel.load_config()
    for module in sel.MODULES:
        for path in sel.select(module)[0]:
            assert sel.exclusion_reason(path, config) is None, path
            assert path.name not in {Path(f).name for f in config["files"]}, path


def test_exclusions_are_justified_and_not_stale():
    sel = _selection()
    config = sel.load_config()
    for name, rule in config["rules"].items():
        assert len(rule["reason"]) > 30, name
        matching = [
            p for p in (REPO / "tests").glob("test_*.py") if re.search(rule["regex"], p.read_text("utf-8", "replace"))
        ]
        assert matching, f"rule {name} matches no test file any more"
    for rel, reason in config["files"].items():
        assert (REPO / rel).is_file(), f"{rel} no longer exists"
        assert len(reason) > 15, rel


def test_configure_writes_the_selected_tests_into_setup_cfg(tmp_path):
    sel = _selection()
    cfg = tmp_path / "setup.cfg"
    cfg.write_text((REPO / "setup.cfg").read_text(encoding="utf-8"), encoding="utf-8")
    plan.configure(("classifier",), cfg)
    parser = configparser.ConfigParser()
    parser.read(cfg, encoding="utf-8")
    assert parser["mutmut"]["pytest_add_cli_args_test_selection"].split() == sel.selection_args("classifier")
    plan.configure(("automation",), cfg)  # a second call replaces the block, never appends
    parser = configparser.ConfigParser()
    parser.read(cfg, encoding="utf-8")
    assert parser["mutmut"]["pytest_add_cli_args_test_selection"].split() == sel.selection_args("automation")


_SAMPLE = '''\
import os


def keep(a):
    """doc"""
    return a + 1


def drop(
    a,
    b=(1, 2),
) -> int:  # trailing note
    return a


class C:
    @staticmethod
    async def also_drop(x):
        return x

    def keep_me(self):
        return 1
'''


def test_skip_all_but_switches_off_exactly_the_functions_outside_the_job():
    out = plan.skip_all_but(_SAMPLE, {"x_keep", f"x{SEP}C{SEP}keep_me"})
    assert plan.PRAGMA.strip() in out
    marked = [ln for ln in out.splitlines() if "pragma: no mutate block" in ln]
    assert marked == [
        ") -> int:  # trailing note  # pragma: no mutate block",
        "    async def also_drop(x):  # pragma: no mutate block",
    ]
    ast.parse(out)  # still valid python, same code
    assert [f.qualname for f in plan.enumerate_functions(out)] == [
        f.qualname for f in plan.enumerate_functions(_SAMPLE)
    ]
    assert [ln.split("#")[0].rstrip() for ln in out.splitlines()] == [
        ln.split("#")[0].rstrip() for ln in _SAMPLE.splitlines()
    ]


def test_skip_all_but_on_the_real_automation_source_leaves_a_parseable_file_and_only_the_kept_functions():
    src = (REPO / "custom_components" / "climate_advisor" / "automation.py").read_text(encoding="utf-8")
    funcs = plan.enumerate_functions(src)
    keep = {f.mangled for f in funcs[:5]}
    out = plan.skip_all_but(src, keep)
    ast.parse(out)
    assert out.count("pragma: no mutate block") == len(funcs) - len(keep)


def test_a_test_that_reads_a_mutated_module_as_text_gets_the_real_file(tmp_path):
    """Issue #2101: which tests failed depended on the functions of the week, so a list of them was always behind."""
    from tools import mutation_real_source as real_source

    package = "custom_components/climate_advisor"
    for root, text in ((tmp_path, "real"), (tmp_path / "mutants", "mutated")):
        (root / package).mkdir(parents=True)
        for name in ("automation.py", "comfort_band.py", "classifier.py", "coordinator.py"):
            (root / package / name).write_text(text, encoding="utf-8")
    copy = tmp_path / "mutants" / package
    before = open, io.open
    undo = real_source.install(tmp_path / "mutants")
    try:
        assert (copy / "automation.py").read_text(encoding="utf-8") == "real"
        assert (copy / "comfort_band.py").read_text(encoding="utf-8") == "real"
        with open(str(copy / "classifier.py"), encoding="utf-8") as f:
            assert f.read() == "real"
        assert (copy / "coordinator.py").read_text(encoding="utf-8") == "mutated"  # never mutated: left alone
        (copy / "automation.py").write_text("mutated again", encoding="utf-8")  # a write stays in the copy
    finally:
        undo()
    assert (open, io.open) == before
    assert (copy / "automation.py").read_text(encoding="utf-8") == "mutated again"
    assert (tmp_path / package / "automation.py").read_text(encoding="utf-8") == "real"
    real_source.install(tmp_path)()  # an ordinary checkout: nothing is redirected
    assert (open, io.open) == before
