#!/usr/bin/env python3
"""Which functions the weekly mutation run covers this week (Issue #1972).

``mutmut`` changes one operator or constant at a time in a function and re-runs the tests that cover it; a mutant
the tests do not notice is a place where a wrong decision would ship unseen (coverage only shows the line ran).
The engine (``automation.py`` and every file that took code out of it: the "automation" module below, listed in
``tools/mutation_tests.json``) is too large to mutate in one job (over 26,000 lines), so it is mutated in a fixed
number of small slices, ``SLICES_PER_RUN`` of them in parallel every week, and ``classifier.py`` (small) is mutated in
full every week.

Sizing, from measurements (a job mutating this repository: about 11 s per mutant with one child process and about
1.3 mutants per source line, so about 14 s of work per source line):

* a job is capped at about ``ROTATION_JOB_CAP`` = 1,000 source lines: 1,000 x 14 s = 238 minutes with one child,
  about 80 with the three the workflow uses, inside the 300-minute job limit either way (the first design, 12 slices of
  1,372-3,266 lines and a changed-function job of up to 3,500 lines, needed about 330-835 minutes with one child and
  110-280 with three before the stats run, too close to the limit or past it);
* ``ROTATION_SLICES`` = 74 slices of hash-assigned functions measure 58-992 lines (average 355; the largest function
  is 845 lines, so the cap is the one a slice can still just meet), and ``SLICES_PER_RUN`` = 8 of them run each
  week as a matrix, so a full rotation of the engine is ceil(74 / 8) = **10 weeks**;
* a weekly run is therefore at most 10 jobs (8 slices, the changed functions, classifier), each its own runner.

The plan is a pure function of the date and the git history, so no state is stored between runs:

* **classifier.py**: every function, every week (job ``classifier``).
* **the engine's rotation** (jobs ``automation-sNN``): a function belongs to slice ``sha256(qualified name) mod
  ROTATION_SLICES`` for good, whatever else changes around it and whichever of the engine's files it is in, so the
  slices stay put as the engine grows and a function that moves to a file of its own keeps its slice
  (a method that goes to another class gets a new name, so a new slice, and counts as changed once). Week ``w``
  (whole weeks since ``EPOCH``) runs the ``SLICES_PER_RUN`` slices starting at ``w * SLICES_PER_RUN`` (modulo
  ``ROTATION_SLICES``): **every function is mutated within ``ROTATION_WEEKS`` weeks**.
* **the engine's changed functions** (job ``automation-changed``): the functions whose code differs from the last
  commit at least ``--days`` (7) days old (compared as syntax trees, so a comment, a line shift elsewhere or a move to
  another of the engine's files does not count; a new function counts). They go first: they run in their own job every
  week, up to ``CHANGED_WEIGHT_CAP`` (the same 1,000 source lines as a slice); the rest are listed as deferred (the
  rotation still reaches them).

``mutmut run`` takes mutant-name globs, ``<module>.<mangled function>__mutmut_*``. mutmut 3 mangles a module
function ``f`` to ``x_f`` and a method ``m`` of class ``C`` to ``xǁCǁm`` (a nested class is ``Outer.Inner``);
``enumerate_functions`` follows mutmut's own rule (module functions and methods of classes, nested at any depth by
class only), so a name here is a name in ``mutants/<file>.meta``.

Usage::

    python tools/mutation_plan.py plan [--date YYYY-MM-DD] [--days 7] [--module classifier|automation|all]
                                       [--slice N|all|auto] [--out-dir DIR] [--github-output FILE]
    python tools/mutation_plan.py show     # this week's plan, with sizes (nothing written)
    python tools/mutation_plan.py rotation # the whole rotation: slice sizes and the weeks they run
    python tools/mutation_plan.py configure --module M   # setup.cfg: mutate only module M (what a job does)

``plan`` writes ``plan.json`` and one ``<job>.patterns`` file per job (one mutant glob per line) into ``--out-dir``
and prints the job matrix as JSON (``--github-output`` appends ``matrix=`` and ``jobs=`` for GitHub Actions).
Standard library only.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import io
import json
import re
import subprocess
import sys
import tokenize
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
PACKAGE_DIR = "custom_components/climate_advisor"
# module -> its files, the main one first (tools/mutation_tests.json "modules", the one list)
MODULES: dict[str, tuple[str, ...]] = {
    name: tuple(f"{PACKAGE_DIR}/{f}" for f in files)
    for name, files in json.loads((REPO / "tools" / "mutation_tests.json").read_text(encoding="utf-8"))[
        "modules"
    ].items()
}
# The rotation: the engine is cut into this many fixed slices. Changing it moves every function to another slice
# and invalidates the per-slice floors (tools/mutation_floors.json records the value it was set for). 74 is the
# smallest count in 30-120 for which every slice of the automation.py it was chosen for was under ROTATION_JOB_CAP
# (largest: 974).
ROTATION_SLICES = 74
# How many slices run in parallel each week (one job, one runner each).
SLICES_PER_RUN = 8
# Weeks for every slice to run once: ceil(ROTATION_SLICES / SLICES_PER_RUN).
ROTATION_WEEKS = -(-ROTATION_SLICES // SLICES_PER_RUN)
# The size a job should stay at or under, in source lines (see the sizing above). A slice can drift above it as the
# engine grows: `rotation` and the plan's description say so, and the test allows ROTATION_CAP_HEADROOM before it fails.
ROTATION_JOB_CAP = 1000
ROTATION_CAP_HEADROOM = 1.25
# A Monday; the slices of a week are counted from the whole weeks since this day.
EPOCH = date(2026, 1, 5)
# Functions changed in the window run in their own job, up to this many source lines (the same cap as a slice).
CHANGED_WEIGHT_CAP = ROTATION_JOB_CAP
CHANGED_DAYS = 7
CLASS_SEP = "ǁ"  # mutmut's separator between the parts of a method's mangled name
# mutmut never mutates these (mutation/file_mutation.py NEVER_MUTATE_FUNCTION_NAMES)
NEVER_MUTATED = {"__getattribute__", "__setattr__", "__new__"}


@dataclass(frozen=True)
class Func:
    """One function or method mutmut can mutate."""

    qualname: str  # "AutomationEngine.apply_classification" or "helper"
    mangled: str  # "xǁAutomationEngineǁapply_classification" or "x_helper": the name in mutmut's mutant keys
    start: int  # first line, decorators included
    end: int
    digest: str  # hash of the syntax tree: unchanged code gives an unchanged digest
    path: str = ""  # the file it is in, relative to the repository

    @property
    def weight(self) -> int:
        """Source lines: a stand-in for how many mutants the function has (mutants per line is steady)."""
        return self.end - self.start + 1


def mangle(name: str, class_name: str | None) -> str:
    """mutmut's mangled function name (mutation/trampoline_templates.py ``mangle_function_name``)."""
    return f"x{CLASS_SEP}{class_name}{CLASS_SEP}{name}" if class_name else f"x_{name}"


def enumerate_functions(source: str, path: str = "") -> list[Func]:
    """Every function mutmut mutates in ``source`` (the text of ``path``): module functions and methods, in order."""
    tree = ast.parse(source)
    out: list[Func] = []

    def visit(body: list[ast.stmt], class_name: str = "") -> None:
        for node in body:
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                if node.name in NEVER_MUTATED:
                    continue
                start = min([node.lineno, *(d.lineno for d in node.decorator_list)])
                digest = hashlib.sha256(ast.dump(node, annotate_fields=False).encode()).hexdigest()[:12]
                qual = f"{class_name}.{node.name}" if class_name else node.name
                out.append(
                    Func(
                        qual, mangle(node.name, class_name or None), start, node.end_lineno or node.lineno, digest, path
                    )
                )
            elif isinstance(node, ast.ClassDef):
                visit(node.body, f"{class_name}.{node.name}" if class_name else node.name)

    visit(tree.body)
    return out


def module_functions(module: str, repo: Path = REPO) -> list[Func]:
    """Every function of a module's files, file by file."""
    return [
        f for path in MODULES[module] if (repo / path).is_file() for f in enumerate_functions(_read(repo, path), path)
    ]


def _read(repo: Path, path: str) -> str:
    return (repo / path).read_text(encoding="utf-8")


def module_dotted(path: str) -> str:
    """``custom_components/climate_advisor/automation.py`` -> ``custom_components.climate_advisor.automation``."""
    return path[: -len(".py")].replace("/", ".")


def pattern_for(module_path: str, func: Func) -> str:
    """The mutant-name glob that selects every mutant of ``func``."""
    return f"{module_dotted(module_path)}.{func.mangled}__mutmut_*"


def slice_of(func: Func, slices: int = ROTATION_SLICES) -> int:
    """The rotation slice a function belongs to: fixed by its name alone, so it never moves when other code changes."""
    return int(hashlib.sha256(func.qualname.encode()).hexdigest()[:8], 16) % slices


def week_slices(today: date, slices: int = ROTATION_SLICES, per_run: int = SLICES_PER_RUN) -> list[int]:
    """The slices that run in the week of ``today`` (the weeks are counted from ``EPOCH``, a Monday), in order.

    Week ``w`` takes ``per_run`` consecutive slices starting at ``w * per_run``, wrapping round, so any
    ``ceil(slices / per_run)`` consecutive weeks run every slice at least once.
    """
    start = ((today - EPOCH).days // 7) * per_run
    return sorted({(start + i) % slices for i in range(min(per_run, slices))})


def _git(args: list[str], repo: Path) -> str | None:
    proc = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=False)
    return proc.stdout if proc.returncode == 0 else None


def base_commit(today: date, days: int, repo: Path = REPO) -> str | None:
    """The newest commit at least ``days`` days older than the end of ``today`` (None: the history is that short)."""
    cutoff = (today + timedelta(days=1) - timedelta(days=days)).isoformat()
    out = _git(["rev-list", "-1", f"--before={cutoff}T00:00:00Z", "HEAD"], repo)
    return out.strip() or None if out is not None else None


def changed_functions(current: list[Func], base_sources: list[str]) -> list[Func]:
    """The functions of ``current`` that are new or whose syntax tree is in none of ``base_sources`` (the module's files
    as they were): a function that only moved to another of the files is not changed."""
    if not base_sources:
        return []  # no history to compare with: report nothing changed rather than everything
    try:
        before = {(f.mangled, f.digest) for source in base_sources for f in enumerate_functions(source)}
    except SyntaxError:
        return []
    return [f for f in current if (f.mangled, f.digest) not in before]


def source_at(ref: str, module_path: str, repo: Path = REPO) -> str | None:
    return _git(["show", f"{ref}:{module_path}"], repo)


@dataclass
class Job:
    id: str  # "classifier", "automation-s03", "automation-changed"
    module: str  # the module's main file: "classifier.py" / "automation.py"
    kind: str  # "full" | "rotation" | "changed"
    slice: int | None
    functions: list[str] = field(default_factory=list)  # mangled names
    qualnames: list[str] = field(default_factory=list)
    patterns: list[str] = field(default_factory=list)
    weight: int = 0
    deferred: list[str] = field(default_factory=list)  # changed functions over the cap
    files: dict[str, list[str]] = field(default_factory=dict)  # file name -> mangled names of its functions here

    @property
    def unit(self) -> str:
        """The name a floor is recorded under: the module, plus the slice for a rotation job."""
        return f"{self.module}#{self.slice:02d}" if self.kind == "rotation" else self.module

    def to_json(self) -> dict:
        return {
            "id": self.id,
            "unit": self.unit,
            "module": self.module,
            "kind": self.kind,
            "slice": self.slice,
            "functions": self.functions,
            "qualnames": self.qualnames,
            "weight": self.weight,
            "deferred": self.deferred,
            "patterns": self.patterns,
            "files": self.files,
        }


def _job(job_id: str, module: str, kind: str, slice_no: int | None, funcs: list[Func]) -> Job:
    files: dict[str, list[str]] = {}
    for f in funcs:
        files.setdefault(Path(f.path).name, []).append(f.mangled)
    return Job(
        id=job_id,
        module=Path(MODULES[module][0]).name,
        kind=kind,
        slice=slice_no,
        functions=[f.mangled for f in funcs],
        qualnames=[f.qualname for f in funcs],
        patterns=[pattern_for(f.path, f) for f in funcs],
        files=files,
        weight=sum(f.weight for f in funcs),
    )


def build_plan(
    today: date,
    *,
    modules: tuple[str, ...] = ("classifier", "automation"),
    slice_choice: str = "auto",
    days: int = CHANGED_DAYS,
    repo: Path = REPO,
    slices: int = ROTATION_SLICES,
    per_run: int = SLICES_PER_RUN,
    changed_cap: int = CHANGED_WEIGHT_CAP,
) -> list[Job]:
    """The jobs of the run: classifier in full, this week's automation slices (or all/one), then the changed ones."""
    jobs: list[Job] = []
    if "classifier" in modules:
        jobs.append(_job("classifier", "classifier", "full", None, module_functions("classifier", repo)))
    if "automation" in modules:
        funcs = module_functions("automation", repo)
        if slice_choice == "all":
            wanted = list(range(slices))
        elif slice_choice == "auto":
            wanted = week_slices(today, slices, per_run)
        else:
            wanted = [int(slice_choice)]
            if not 0 <= wanted[0] < slices:
                raise ValueError(f"slice must be 0-{slices - 1}, got {slice_choice}")
        for n in wanted:
            sel = [f for f in funcs if slice_of(f, slices) == n]
            jobs.append(_job(f"automation-s{n:02d}", "automation", "rotation", n, sel))
        if slice_choice == "auto":  # the changed-function job belongs to the scheduled shape of the week
            ref = base_commit(today, days, repo)
            sources = [source_at(ref, path, repo) for path in MODULES["automation"]] if ref else []
            changed = changed_functions(funcs, [s for s in sources if s is not None])  # a file can be newer than ref
            kept: list[Func] = []
            deferred: list[Func] = []
            used = 0
            for f in sorted(changed, key=lambda f: (f.weight, f.qualname)):  # small first: more functions covered
                if used + f.weight <= changed_cap:
                    kept.append(f)
                    used += f.weight
                else:
                    deferred.append(f)
            if kept:
                job = _job("automation-changed", "automation", "changed", None, kept)
                job.deferred = [f.qualname for f in deferred]
                jobs.append(job)
    return jobs


def _set_block(text: str, key: str, values: list[str]) -> str:
    """Replace the multi-line ``key =`` block of a setup.cfg ``[mutmut]`` section, or add it after ``only_mutate``."""
    body = "".join(f"    {v}\n" for v in values)
    block = re.compile(rf"^{key}[ \t]*=[ \t]*\n(?:[ \t]+\S.*\n)+", re.MULTILINE)
    if block.search(text):
        return block.sub(lambda _m: f"{key} =\n{body}", text, count=1)
    anchor = re.compile(r"^only_mutate[ \t]*=[ \t]*\n(?:[ \t]+\S.*\n)+", re.MULTILINE)
    found = anchor.search(text)
    if not found:
        raise ValueError("no only_mutate block in setup.cfg")
    return text[: found.end()] + f"{key} =\n{body}" + text[found.end() :]


PRAGMA = "  # pragma: no mutate block"


def _header_ends(source: str) -> dict[int, tuple[int, int]]:
    """``def`` keyword line -> (row, column) where that header ends: the newline that follows its colon."""
    ends: dict[int, tuple[int, int]] = {}
    pending: int | None = None  # the def line of the logical line being read
    at_start = True
    after_async = False
    for tok in tokenize.generate_tokens(io.StringIO(source).readline):
        if tok.type in (tokenize.NL, tokenize.COMMENT, tokenize.INDENT, tokenize.DEDENT):
            continue
        if tok.type == tokenize.NEWLINE:
            if pending is not None:
                ends[pending] = tok.start
            pending, at_start, after_async = None, True, False
            continue
        if (at_start or after_async) and tok.string == "def":
            pending = tok.start[0]
        after_async = at_start and tok.string == "async"
        at_start = False
    return ends


def skip_all_but(source: str, keep: set[str]) -> str:
    """``source`` with ``# pragma: no mutate block`` on every function outside ``keep`` (mangled names).

    mutmut makes every mutant of a file before it runs any, and writes them all into one generated module: for
    automation.py that is several GB and several minutes. A job only needs its own functions' mutants, so the rest are
    switched off for this run; the file's other code and every test see exactly the production source.
    """
    ends = _header_ends(source)
    lines = source.splitlines(keepends=True)
    marks: dict[int, int] = {}
    for func in enumerate_functions(source):
        if func.mangled in keep:
            continue
        node_line = _def_line(source, func)
        row_col = ends.get(node_line)
        if row_col:
            marks[row_col[0]] = row_col[1]
    for row, col in marks.items():
        line = lines[row - 1]
        lines[row - 1] = line[:col] + PRAGMA + line[col:]
    return "".join(lines)


def _def_line(source: str, func: Func) -> int:
    """The line of the ``def`` keyword of ``func`` (after its decorators)."""
    lines = source.splitlines()
    for n in range(func.start, func.end + 1):
        text = lines[n - 1].lstrip()
        if text.startswith(("def ", "async def ")):
            return n
    return func.start


def prepare(job_id: str, plan: Path, cfg_repo: Path = REPO) -> dict[Path, str]:
    """Switch off, in the working copy, every engine function the job does not own; returns each file's text before."""
    jobs = {j["id"]: j for j in json.loads(plan.read_text(encoding="utf-8"))["jobs"]}
    job = jobs[job_id]
    module = job["module"].removesuffix(".py")
    originals = {cfg_repo / path: _read(cfg_repo, path) for path in MODULES[module]}
    if module == "automation":
        for path, original in originals.items():
            path.write_text(skip_all_but(original, set(job["files"].get(path.name, []))), encoding="utf-8")
    return originals


def configure(modules: tuple[str, ...], cfg_path: Path | None = None) -> str:
    """Point ``setup.cfg`` at the files of ``modules`` only (the files to mutate and the tests to run); returns the text
    it replaced.

    mutmut makes the mutants of every file listed in ``only_mutate`` before it runs anything, which for automation.py
    takes minutes and gigabytes, and its stats run executes every test path it is given: each job lists only its own
    module and the test files that reach it (``tools/mutation_tests.py``).
    """
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import mutation_tests

    cfg_path = cfg_path or REPO / "setup.cfg"
    original = cfg_path.read_text(encoding="utf-8")
    tests: list[str] = []
    for module in modules:
        tests += [t for t in mutation_tests.selection_args(module) if t not in tests]
    text = _set_block(original, "only_mutate", [path for m in modules for path in MODULES[m]])
    text = _set_block(text, "pytest_add_cli_args_test_selection", tests)
    cfg_path.write_text(text, encoding="utf-8")
    return original


def matrix_of(jobs: list[Job]) -> dict:
    return {"include": [{"job": j.id, "module": j.module, "kind": j.kind, "weight": j.weight} for j in jobs]}


def write_plan(jobs: list[Job], out_dir: Path, today: date) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "plan.json").write_text(
        json.dumps(
            {"date": today.isoformat(), "slices": ROTATION_SLICES, "jobs": [j.to_json() for j in jobs]}, indent=1
        ),
        encoding="utf-8",
    )
    for j in jobs:
        (out_dir / f"{j.id}.patterns").write_text("\n".join(j.patterns) + "\n", encoding="utf-8")


def rotation_table(repo: Path = REPO, slices: int = ROTATION_SLICES) -> list[tuple[int, int, int]]:
    """``(slice, functions, source lines)`` for every slice of the engine."""
    funcs = module_functions("automation", repo)
    return [
        (n, len(sel := [f for f in funcs if slice_of(f, slices) == n]), sum(f.weight for f in sel))
        for n in range(slices)
    ]


def describe(jobs: list[Job], today: date) -> str:
    week = ", ".join(f"{n:02d}" for n in week_slices(today))
    lines = [f"mutation plan for {today.isoformat()} (week slices {week} of {ROTATION_SLICES})"]
    for j in jobs:
        lines.append(f"  {j.id:20s} {j.kind:9s} {len(j.functions):4d} functions {j.weight:6d} lines")
        if j.deferred:
            lines.append(f"    {len(j.deferred)} changed over the {CHANGED_WEIGHT_CAP}-line cap, left to the rotation")
        if j.kind == "rotation" and j.weight > ROTATION_JOB_CAP:
            lines.append(
                f"    over the {ROTATION_JOB_CAP}-line job cap: raise ROTATION_SLICES and re-measure the floors"
            )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("plan", "show"):
        p = sub.add_parser(name)
        p.add_argument(
            "--date", type=date.fromisoformat, default=None, help="the day to plan for (default: today, UTC)"
        )
        p.add_argument("--days", type=int, default=CHANGED_DAYS)
        p.add_argument("--module", choices=("classifier", "automation", "all"), default="all")
        p.add_argument("--slice", default="auto", help="auto (this week's slices), a number, or all")
        if name == "plan":
            p.add_argument("--out-dir", type=Path, default=REPO / "mutation-plan")
            p.add_argument("--github-output", type=Path)
    sub.add_parser("rotation")
    p = sub.add_parser("prepare", help="switch off, in the working copy, the engine functions a job does not own")
    p.add_argument("--plan", type=Path, required=True)
    p.add_argument("--job", required=True)
    p = sub.add_parser("configure", help="make setup.cfg mutate only one module (a job's own)")
    p.add_argument("--module", choices=("classifier", "automation"), required=True)
    args = parser.parse_args(argv)

    if args.command == "rotation":
        rows = rotation_table()
        print(
            f"the engine ({len(MODULES['automation'])} files): {ROTATION_SLICES} slices, {SLICES_PER_RUN} per week, "
            f"every function mutated within "
            f"{ROTATION_WEEKS} weeks (job cap {ROTATION_JOB_CAP} lines)"
        )
        for n, count, lines in rows:
            flag = "  OVER THE CAP" if lines > ROTATION_JOB_CAP else ""
            print(f"  slice {n:02d}: {count:4d} functions {lines:6d} lines{flag}")
        print(f"largest slice: {max(r[2] for r in rows)} lines; smallest: {min(r[2] for r in rows)} lines")
        return 0

    if args.command == "prepare":
        prepare(args.job, args.plan)
        print(f"{', '.join(MODULES['automation'])}: functions outside job {args.job} are switched off for this run")
        return 0

    if args.command == "configure":
        configure((args.module,))
        print(f"setup.cfg: only_mutate = {' '.join(MODULES[args.module])}")
        return 0

    today = args.date or date.today()
    modules = ("classifier", "automation") if args.module == "all" else (args.module,)
    jobs = build_plan(today, modules=modules, slice_choice=args.slice, days=args.days)
    print(describe(jobs, today))
    if args.command == "plan":
        write_plan(jobs, args.out_dir, today)
        matrix = json.dumps(matrix_of(jobs), ensure_ascii=False)
        print(matrix)
        if args.github_output:
            with args.github_output.open("a", encoding="utf-8") as fh:
                fh.write(f"matrix={matrix}\njobs={len(jobs)}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
