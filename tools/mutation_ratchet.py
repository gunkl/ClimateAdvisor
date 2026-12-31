#!/usr/bin/env python3
"""Mutation catch-rate report, floors and waiver ledger for the weekly mutation run (Issue #1972).

A *mutant* is the code with one decision changed (a ``<`` made ``<=``, a constant nudged, a call dropped). A test
suite that is any good fails on it ("caught"); one that does not notice ("survived") shows a place where a wrong
decision would ship. ``tools/mutation_plan.py`` chooses the functions each weekly job mutates; this tool turns what
``mutmut`` recorded into numbers, compares them with ``tools/mutation_floors.json`` and judges the waiver ledger
``tools/mutation_waivers.json``.

Report first, then ratchet (owner decision): while ``"enforce": false`` in the floors file the run only reports (a
drop below a floor is a note). Once one full rotation has a floor for every unit, ``enable`` switches enforcement on
and a drop below a floor fails the job.

Units a floor is recorded for: ``classifier.py`` (the whole file) and ``automation.py#NN`` (rotation slice NN of
the engine, ``automation.py`` and the files that took code out of it: a fixed set of functions, see
``mutation_plan.py``). The changed-functions job has no rate floor: with
``"enforce_changed": true`` a surviving mutant in a changed function that has no waiver fails it.

Commands (``results`` are the ``mutation-result-<job>.json`` files ``collect`` writes, one per job)::

    python tools/mutation_ratchet.py collect --plan plan.json --job ID [--mutants-dir mutants] --out FILE
    python tools/mutation_ratchet.py report  FILE... [--summary FILE]    # table + survivors by function; exit 0
    python tools/mutation_ratchet.py check   FILE... [--summary FILE]    # report + floors + waivers; exit 1 on failure
    python tools/mutation_ratchet.py update  FILE...                     # raise floors to the measured rates
    python tools/mutation_ratchet.py status                                # which units still have no floor
    python tools/mutation_ratchet.py enable                              # enforce (needs every unit's floor)
    python tools/mutation_ratchet.py waive   FILE MUTANT --reason TEXT     # record a surviving mutant as equivalent

``mutmut`` runs on Linux (the dev container, CI); ``collect`` reads its ``mutants/*.meta`` files and the rest of
this tool is standard library only. Waivers match a mutant by name AND the hash of its function's syntax tree, so
a waiver can never silently apply to different code: when the function changes, the waiver is stale and the mutant
is judged again.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
FLOORS_FILE = REPO / "tools" / "mutation_floors.json"
WAIVERS_FILE = REPO / "tools" / "mutation_waivers.json"
PACKAGE_DIR = "custom_components/climate_advisor"
FAIL_PREFIX = "MUTATION-FAIL"  # the weekly workflow's failure filer greps for this at the start of a log line

# mutmut's exit codes (mutmut/stats.py ``status_by_exit_code``); anything else it calls "suspicious".
CAUGHT = "caught"
SURVIVED = "survived"
NO_TESTS = "no tests"
SUSPICIOUS = "suspicious"
SKIPPED = "skipped"
NOT_CHECKED = "not checked"
_STATUS_BY_EXIT = {
    0: SURVIVED,
    1: CAUGHT,
    3: CAUGHT,  # an internal pytest error is a kill, as in mutmut
    5: NO_TESTS,
    33: NO_TESTS,
    34: SKIPPED,
    36: CAUGHT,  # timeout: the mutant made the code loop or stall, which the tests notice
    -24: CAUGHT,
    24: CAUGHT,
    152: CAUGHT,
    255: CAUGHT,
    37: CAUGHT,  # caught by the type checker (not enabled here)
    -11: CAUGHT,  # a crash is noticed too
    -9: CAUGHT,
    2: NOT_CHECKED,  # interrupted
}


def status_of(exit_code: int | None) -> str:
    if exit_code is None:
        return NOT_CHECKED
    return _STATUS_BY_EXIT.get(exit_code, SUSPICIOUS)


def floor_of(percent: float) -> float:
    """The floor recorded for a measured rate: rounded down to one decimal."""
    return math.floor(round(percent, 6) * 10) / 10


# ───────────────────────────────────────────────────────────────────────────────────────── results
@dataclass
class Mutant:
    name: str  # full mutmut name, "custom_components.climate_advisor.automation.xǁEngineǁf__mutmut_3"
    function: str  # mangled function name
    status: str
    exit_code: int | None


@dataclass
class Result:
    job: str
    unit: str
    module: str
    kind: str  # full | rotation | changed
    functions: list[str]
    function_hashes: dict[str, str]
    mutants: list[Mutant]
    slice: int | None = None
    deferred: list[str] = field(default_factory=list)
    files: dict[str, list[str]] = field(default_factory=dict)  # file name -> its functions; {}: all are in ``module``

    def functions_by_file(self) -> dict[str, list[str]]:
        return self.files or {self.module: self.functions}

    def hash_of(self, mutant_name: str) -> str | None:
        return self.function_hashes.get(_hash_key(self.module, file_of(mutant_name), function_of(mutant_name)))

    def count(self, status: str) -> int:
        return sum(1 for m in self.mutants if m.status == status)

    @property
    def caught(self) -> int:
        return self.count(CAUGHT)

    @property
    def not_checked(self) -> int:
        return self.count(NOT_CHECKED)

    def rate(self, waived: set[str] = frozenset()) -> float | None:
        """Caught / (caught + survived + no tests + suspicious), as a percentage; waived mutants are left out."""
        counted = [m for m in self.mutants if m.status not in (SKIPPED, NOT_CHECKED) and m.name not in waived]
        if not counted:
            return None
        return 100.0 * sum(1 for m in counted if m.status == CAUGHT) / len(counted)

    def to_json(self) -> dict:
        return {
            "version": 1,
            "job": self.job,
            "unit": self.unit,
            "module": self.module,
            "kind": self.kind,
            "slice": self.slice,
            "functions": self.functions,
            "function_hashes": self.function_hashes,
            "deferred": self.deferred,
            "files": self.files,
            "mutants": [[m.name, m.function, m.status, m.exit_code] for m in self.mutants],
        }

    @classmethod
    def from_json(cls, data: dict) -> Result:
        return cls(
            job=data["job"],
            unit=data["unit"],
            module=data["module"],
            kind=data["kind"],
            slice=data.get("slice"),
            functions=list(data["functions"]),
            function_hashes=dict(data.get("function_hashes", {})),
            deferred=list(data.get("deferred", [])),
            files={k: list(v) for k, v in data.get("files", {}).items()},
            mutants=[Mutant(n, f, s, c) for n, f, s, c in data["mutants"]],
        )


def function_of(mutant_name: str) -> str:
    """``pkg.mod.xǁC ǁf__mutmut_3`` -> ``xǁCǁf`` (mutmut: the part before ``__mutmut_``, after the module path)."""
    return mutant_name.partition("__mutmut_")[0].rpartition(".")[2]


def file_of(mutant_name: str) -> str:
    """``custom_components.climate_advisor.automation.x_f__mutmut_3`` -> ``automation.py`` ("" without a module)."""
    return mutant_name.split(".")[2] + ".py" if mutant_name.count(".") >= 3 else ""


def _hash_key(module: str, file: str, function: str) -> str:
    """A function's key in ``function_hashes``: two files of one module may each have a function of the same name."""
    return function if file in (module, "") else f"{file}:{function}"


def collect(plan: dict, job_id: str, mutants_dir: Path) -> Result:
    """Build a job's result from the ``.meta`` files mutmut wrote for the files its functions are in."""
    job = next(j for j in plan["jobs"] if j["id"] == job_id)
    files = job.get("files") or {job["module"]: job["functions"]}
    mutants: list[Mutant] = []
    hashes: dict[str, str] = {}
    for file, functions in files.items():
        meta = json.loads((mutants_dir / PACKAGE_DIR / (file + ".meta")).read_text(encoding="utf-8"))
        wanted = set(functions)
        mutants += [
            Mutant(name, function_of(name), status_of(code), code)
            for name, code in sorted(meta["exit_code_by_key"].items())
            if function_of(name) in wanted
        ]
        hashes |= {
            _hash_key(job["module"], file, k): v
            for k, v in meta.get("hash_by_function_name", {}).items()
            if k in wanted
        }
    return Result(
        job=job["id"],
        unit=job["unit"],
        module=job["module"],
        kind=job["kind"],
        slice=job.get("slice"),
        functions=job["functions"],
        function_hashes=hashes,
        mutants=mutants,
        deferred=job.get("deferred", []),
        files=job.get("files", {}),
    )


def load_results(paths: list[Path]) -> list[Result]:
    return [Result.from_json(json.loads(p.read_text(encoding="utf-8"))) for p in paths]


# ───────────────────────────────────────────────────────────────────────────────────────── floors
@dataclass
class Floors:
    tolerance: float = 1.0
    enforce: bool = False
    enforce_changed: bool = False
    rotation_slices: int = 74
    units: dict[str, float] = field(default_factory=dict)
    description: str = ""


def load_floors(path: Path = FLOORS_FILE) -> Floors:
    data = json.loads(path.read_text(encoding="utf-8"))
    return Floors(
        tolerance=float(data.get("tolerance", 1.0)),
        enforce=bool(data.get("enforce", False)),
        enforce_changed=bool(data.get("enforce_changed", False)),
        rotation_slices=int(data.get("rotation_slices", 74)),
        units={k: float(v) for k, v in data.get("units", {}).items()},
        description=str(data.get("description", "")),
    )


def save_floors(floors: Floors, path: Path = FLOORS_FILE) -> None:
    payload = {
        "description": floors.description,
        "tolerance": floors.tolerance,
        "enforce": floors.enforce,
        "enforce_changed": floors.enforce_changed,
        "rotation_slices": floors.rotation_slices,
        "units": dict(sorted(floors.units.items())),
    }
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def expected_units(slices: int, modules: tuple[str, ...] = ("classifier.py",)) -> list[str]:
    return [*modules, *(f"automation.py#{n:02d}" for n in range(slices))]


# ───────────────────────────────────────────────────────────────────────────────────────── waivers
@dataclass(frozen=True)
class Waiver:
    mutant: str
    function_hash: str
    reason: str
    added: str


def load_waivers(path: Path = WAIVERS_FILE) -> list[Waiver]:
    """The ledger; rejects a malformed or duplicate entry (a waiver without a reason is not a waiver)."""
    if not path.exists():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    rows = data.get("entries", []) if isinstance(data, dict) else []
    out: list[Waiver] = []
    seen: set[str] = set()
    for raw in rows:
        if not isinstance(raw, dict):
            raise ValueError(f"mutation waiver row is not an object: {raw!r}")
        missing = [k for k in ("mutant", "function_hash", "reason", "added") if not str(raw.get(k, "")).strip()]
        if missing:
            raise ValueError(f"mutation waiver {raw.get('mutant', '?')!r} is missing {missing}")
        if "__mutmut_" not in raw["mutant"]:
            raise ValueError(f"mutation waiver {raw['mutant']!r} is not a mutmut mutant name")
        date.fromisoformat(raw["added"])
        if raw["mutant"] in seen:
            raise ValueError(f"mutation waiver {raw['mutant']!r} is listed twice")
        seen.add(raw["mutant"])
        out.append(Waiver(raw["mutant"], raw["function_hash"], raw["reason"].strip(), raw["added"]))
    return out


def save_waivers(waivers: list[Waiver], path: Path = WAIVERS_FILE) -> None:
    description = _waiver_description(path)
    entries = [
        {"mutant": w.mutant, "function_hash": w.function_hash, "reason": w.reason, "added": w.added}
        for w in sorted(waivers, key=lambda w: w.mutant)
    ]
    path.write_text(
        json.dumps({"description": description, "entries": entries}, indent=1, ensure_ascii=False) + "\n", "utf-8"
    )


def _waiver_description(path: Path) -> str:
    try:
        return str(json.loads(path.read_text(encoding="utf-8")).get("description", ""))
    except OSError, ValueError:
        return ""


# ───────────────────────────────────────────────────────────────────────────────────────── verdict
@dataclass
class Verdict:
    errors: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    waived: set[str] = field(default_factory=set)  # waiver mutant names applied in this run


def _limit(floor: float, floors: Floors) -> float:
    return floor - floors.tolerance


def evaluate(
    results: list[Result],
    floors: Floors,
    waivers: list[Waiver],
    current_functions: dict[str, set[str]] | None = None,
) -> Verdict:
    """Judge a run: waivers first (stale ones fail), then the rate floors and the changed-function survivors.

    ``current_functions`` maps a module file name to the mangled names of its functions today; a waiver for a
    function that is gone is stale. Omitted (None), that check is skipped (no source tree to read).
    """
    v = Verdict()
    by_mutant = {m.name: (r, m) for r in results for m in r.mutants}
    in_scope = {(file, fn) for r in results for file, fns in r.functions_by_file().items() for fn in fns}

    for w in waivers:
        module = file_of(w.mutant)
        fn = function_of(w.mutant)
        if current_functions is not None and module in current_functions and fn not in current_functions[module]:
            v.errors.append(f"stale waiver {w.mutant}: its function no longer exists; remove the entry")
            continue
        found = by_mutant.get(w.mutant)
        if found is None:
            if (module, fn) in in_scope:
                v.errors.append(
                    f"stale waiver {w.mutant}: the function was mutated this run and the mutant no longer exists "
                    f"(its numbering changed with the code); judge the survivors again and remove the entry"
                )
            continue  # a function outside this run's slice: not judged this week
        result, mutant = found
        current_hash = result.hash_of(w.mutant)
        if mutant.status == CAUGHT:
            v.errors.append(f"stale waiver {w.mutant}: the tests now catch it; remove the entry")
        elif current_hash is not None and current_hash != w.function_hash:
            v.errors.append(
                f"stale waiver {w.mutant}: {fn} changed since it was waived (was {w.function_hash}, now "
                f"{current_hash}); decide again whether the surviving mutant is equivalent"
            )
        elif mutant.status == SURVIVED:
            v.waived.add(w.mutant)
        else:
            v.notes.append(f"waiver {w.mutant}: the mutant is {mutant.status} this run; left as it is")

    for r in results:
        label = f"{r.unit} ({r.job})"
        if r.not_checked:
            msg = f"{label}: {r.not_checked} of {len(r.mutants)} mutants were never run (the job stopped early)"
            (v.errors if floors.enforce else v.notes).append(msg)
        rate = r.rate(v.waived)
        if r.kind == "changed":
            survivors = [m for m in r.mutants if m.status == SURVIVED and m.name not in v.waived]
            for fn in sorted({m.function for m in survivors}):
                names = [m.name for m in survivors if m.function == fn]
                msg = (
                    f"{label}: {len(names)} surviving mutant(s) in changed function {fn}: "
                    f"{', '.join(n.rpartition('.')[2] for n in names[:6])}"
                    f"{' ...' if len(names) > 6 else ''}; add the missing assertion or waive an equivalent mutant"
                )
                (v.errors if floors.enforce_changed else v.notes).append(msg)
            continue
        if rate is None:
            v.notes.append(f"{label}: no mutants were counted")
            continue
        floor = floors.units.get(r.unit)
        if floor is None:
            v.notes.append(
                f"{label}: catch rate {rate:.1f}% and no floor yet; record it with `update` once the rotation is in"
            )
        elif rate < _limit(floor, floors):
            msg = (
                f"{label}: catch rate {rate:.1f}% fell below its floor {floor:.1f}% "
                f"({sum(1 for m in r.mutants if m.status == SURVIVED and m.name not in v.waived)} surviving mutants); "
                f"the tests no longer notice some wrong decisions here"
            )
            if floors.enforce:
                v.errors.append(msg)
            else:
                v.notes.append(f"{msg} [report only: enforcement is off]")
        elif floor_of(rate) >= floor + 1.0:
            v.notes.append(f"{label}: {rate:.1f}% is above its floor {floor:.1f}%; raise it with `update`")
    return v


def check_slice_count(plan_slices: int, floors: Floors) -> list[str]:
    if floors.units and plan_slices != floors.rotation_slices:
        return [
            f"the plan has {plan_slices} rotation slices but the floors were recorded for {floors.rotation_slices}: "
            f"functions moved between slices, so re-measure a full rotation and rebuild the floors"
        ]
    return []


def update_floors(results: list[Result], floors: Floors, waivers: list[Waiver]) -> tuple[Floors, list[str]]:
    """Raise floors to the measured rates (never lower one), add units; a run with unrun mutants is not used."""
    changes: list[str] = []
    new = dict(floors.units)
    waived = {w.mutant for w in waivers}
    for r in results:
        if r.kind == "changed":
            continue
        if r.not_checked:
            changes.append(f"{r.unit}: skipped ({r.not_checked} mutants never ran)")
            continue
        rate = r.rate(waived)
        if rate is None:
            continue
        measured = floor_of(rate)
        old = new.get(r.unit)
        if old is None:
            new[r.unit] = measured
            changes.append(f"{r.unit}: added at {measured:.1f}%")
        elif measured > old:
            new[r.unit] = measured
            changes.append(f"{r.unit}: {old:.1f}% -> {measured:.1f}%")
    return (
        Floors(
            floors.tolerance, floors.enforce, floors.enforce_changed, floors.rotation_slices, new, floors.description
        ),
        changes,
    )


# ───────────────────────────────────────────────────────────────────────────────────────── report
def report_markdown(results: list[Result], floors: Floors, v: Verdict, max_functions: int = 60) -> str:
    lines = [
        "## Mutation testing (Issue #1972)",
        "",
        f"Enforcement: {'on' if floors.enforce else 'off (report only until every unit has a floor)'}.",
        "",
        "| Job | Unit | Functions | Mutants | Caught | Survived | No tests | Waived | Catch rate | Floor |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in sorted(results, key=lambda r: r.job):
        waived = sum(1 for m in r.mutants if m.name in v.waived)
        rate = r.rate(v.waived)
        floor = floors.units.get(r.unit)
        lines.append(
            f"| {r.job} | `{r.unit}` | {len(r.functions)} | {len(r.mutants)} | {r.caught} | "
            f"{r.count(SURVIVED) - waived} | {r.count(NO_TESTS)} | {waived} | "
            f"{'-' if rate is None else f'{rate:.1f}%'} | {'-' if floor is None else f'{floor:.1f}%'} |"
        )
    deferred = [(r.job, q) for r in results for q in r.deferred]
    if deferred:
        lines += [
            "",
            f"{len(deferred)} changed function(s) did not fit the changed-function budget; the rotation reaches them.",
        ]
    survivors: dict[tuple[str, str], list[str]] = {}
    for r in results:
        for m in r.mutants:
            if m.status in (SURVIVED, NO_TESTS) and m.name not in v.waived:
                survivors.setdefault((file_of(m.name) or r.module, m.function), []).append(m.name)
    if survivors:
        lines += [
            "",
            "### Surviving mutants by function",
            "",
            "`mutmut show <name>` prints the change a mutant made.",
            "",
        ]
        ranked = sorted(survivors.items(), key=lambda kv: (-len(kv[1]), kv[0]))
        for (module, fn), names in ranked[:max_functions]:
            short = ", ".join(n.rpartition("__mutmut_")[2] for n in names[:12])
            lines.append(f"- `{module}` `{fn}`: {len(names)} (mutants {short}{' ...' if len(names) > 12 else ''})")
        if len(ranked) > max_functions:
            lines.append(
                f"- ... {len(ranked) - max_functions} more functions (the full list is in the result artifact)"
            )
    if v.errors or v.notes:
        lines.append("")
        lines += [f"- **FAIL** {e}" for e in v.errors]
        lines += [f"- note: {n}" for n in v.notes]
    return "\n".join(lines) + "\n"


# ───────────────────────────────────────────────────────────────────────────────────────── cli
def _current_functions() -> dict[str, set[str]]:
    sys.path.insert(0, str(REPO / "tools"))
    import mutation_plan  # noqa: PLC0415

    return {
        Path(path).name: {f.mangled for f in mutation_plan.enumerate_functions((REPO / path).read_text("utf-8"))}
        for paths in mutation_plan.MODULES.values()
        for path in paths
    }


def _append(path: Path | None, text: str) -> None:
    if path:
        with path.open("a", encoding="utf-8") as fh:
            fh.write(text)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("collect")
    p.add_argument("--plan", type=Path, required=True)
    p.add_argument("--job", required=True)
    p.add_argument("--mutants-dir", type=Path, default=Path("mutants"))
    p.add_argument("--out", type=Path, required=True)
    for name in ("report", "check", "update"):
        p = sub.add_parser(name)
        p.add_argument("results", nargs="+", type=Path)
        if name != "update":
            p.add_argument("--summary", type=Path)
        if name == "check":
            p.add_argument("--slices", type=int, help="the plan's rotation slice count (default: the floors' own)")
    sub.add_parser("status")
    sub.add_parser("enable")
    p = sub.add_parser("waive")
    p.add_argument("result", type=Path)
    p.add_argument("mutant")
    p.add_argument("--reason", required=True)
    parser.add_argument("--floors", type=Path, default=FLOORS_FILE, help=argparse.SUPPRESS)
    parser.add_argument("--waivers", type=Path, default=WAIVERS_FILE, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    if args.command == "collect":
        plan = json.loads(args.plan.read_text(encoding="utf-8"))
        result = collect(plan, args.job, args.mutants_dir)
        args.out.write_text(json.dumps(result.to_json(), ensure_ascii=False), encoding="utf-8")
        print(
            f"{result.unit}: {len(result.mutants)} mutants, {result.caught} caught, {result.count(SURVIVED)} survived"
        )
        return 0

    floors = load_floors(args.floors)
    waivers = load_waivers(args.waivers)

    if args.command == "status":
        missing = [u for u in expected_units(floors.rotation_slices) if u not in floors.units]
        print(
            f"{len(floors.units)} of {len(expected_units(floors.rotation_slices))} units have a floor; "
            f"enforce={floors.enforce}"
        )
        for u in missing:
            print(f"  no floor yet: {u}")
        return 0
    if args.command == "enable":
        missing = [u for u in expected_units(floors.rotation_slices) if u not in floors.units]
        if missing:
            print(f"cannot enable enforcement: no floor yet for {', '.join(missing)}", file=sys.stderr)
            return 1
        floors.enforce = True
        save_floors(floors, args.floors)
        print("enforcement on: a catch rate below a floor now fails the weekly job")
        return 0
    if args.command == "waive":
        result = load_results([args.result])[0]
        mutant = next((m for m in result.mutants if m.name == args.mutant), None)
        if mutant is None or mutant.status != SURVIVED:
            print(f"{args.mutant} is not a surviving mutant in {args.result}", file=sys.stderr)
            return 1
        if any(w.mutant == args.mutant for w in waivers):
            print(f"{args.mutant} is already waived", file=sys.stderr)
            return 1
        digest = result.hash_of(mutant.name)
        if not digest:
            print(f"no function hash for {mutant.function} in {args.result}", file=sys.stderr)
            return 1
        save_waivers(
            [*waivers, Waiver(args.mutant, digest, args.reason.strip(), date.today().isoformat())], args.waivers
        )
        print(f"waived {args.mutant}")
        return 0

    results = load_results(args.results)
    if args.command == "update":
        new, changes = update_floors(results, floors, waivers)
        save_floors(new, args.floors)
        print("\n".join(changes) or "floors unchanged")
        return 0

    try:
        current = _current_functions()
    except OSError:
        current = None
    v = evaluate(results, floors, waivers, current)
    if args.command == "check":
        slices = args.slices if args.slices is not None else floors.rotation_slices
        v.errors.extend(check_slice_count(slices, floors))
    table = report_markdown(results, floors, v)
    print(table)
    _append(args.summary, table)
    if args.command == "report":
        return 0
    for note in v.notes:
        print(f"note: {note}")
    for err in v.errors:
        print(f"{FAIL_PREFIX} {err}")
    print(f"mutation ratchet: {len(results)} job(s), {len(v.errors)} failure(s)")
    return 1 if v.errors else 0


if __name__ == "__main__":
    sys.exit(main())
