#!/usr/bin/env python3
"""Which unit-test files a mutation job runs (Issue #1972).

mutmut's stats run executes the test paths it is given against the mutated tree. Running all of ``tests/`` is slow
(tens of minutes) and trips on tests that read the source text or replay whole scenario corpora, so each job runs
the test files that import its module (any of its files, ``"modules"`` in the JSON below): a mutant in
``classifier.py`` can only be caught by a test that reaches ``classifier.py``. The
choice is computed, not listed by hand, so a new test that imports the module joins by itself.

``tools/mutation_tests.json`` holds the exclusions (regex rules over file text and named files), each with a reason.

    python tools/mutation_tests.py list --module classifier      # the selected files, one per line
    python tools/mutation_tests.py excluded --module classifier  # the files that import it but were left out, with why
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
TESTS = REPO / "tests"
CONFIG = REPO / "tools" / "mutation_tests.json"


def load_config(path: Path = CONFIG) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


MODULES = tuple(load_config()["modules"])


def imported_names(source: str) -> set[str]:
    """Every module or name a test file imports (last dotted part), including ``importlib.import_module("a.b")``."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return set()
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            names.add((node.module or "").split(".")[-1])
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.Import):
            names.update(alias.name.split(".")[-1] for alias in node.names)
        elif (
            isinstance(node, ast.Call)
            and getattr(node.func, "attr", "") == "import_module"
            and node.args
            and isinstance(node.args[0], ast.Constant)
        ):
            names.add(str(node.args[0].value).split(".")[-1])
    return names


def candidates(module: str, tests_dir: Path = TESTS) -> list[Path]:
    """The test files that import any of the module's files."""
    stems = {f.removesuffix(".py") for f in load_config()["modules"][module]}
    found = []
    for path in sorted(tests_dir.glob("test_*.py")):
        if stems & imported_names(path.read_text(encoding="utf-8", errors="replace")):
            found.append(path)
    return found


def exclusion_reason(path: Path, config: dict, repo: Path = REPO) -> str | None:
    rel = path.relative_to(repo).as_posix()
    if rel in config["files"]:
        return config["files"][rel]
    text = path.read_text(encoding="utf-8", errors="replace")
    for rule in config["rules"].values():
        if re.search(rule["regex"], text):
            return rule["reason"]
    return None


def select(module: str, config: dict | None = None, tests_dir: Path = TESTS, repo: Path = REPO):
    """(selected, excluded) where excluded is a list of (path, reason)."""
    config = config or load_config()
    chosen = candidates(module, tests_dir)
    for extra in config["extra"].get(module, []):
        path = repo / extra
        if path not in chosen:
            chosen.append(path)
    selected, excluded = [], []
    for path in sorted(chosen):
        reason = exclusion_reason(path, config, repo)
        (excluded.append((path, reason)) if reason else selected.append(path))
    return selected, excluded


def selection_args(module: str) -> list[str]:
    """The pytest paths for ``pytest_add_cli_args_test_selection``, repo-relative with forward slashes."""
    selected, _ = select(module)
    return [p.relative_to(REPO).as_posix() for p in selected]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("list", "excluded"))
    parser.add_argument("--module", choices=MODULES, required=True)
    args = parser.parse_args(argv)
    selected, excluded = select(args.module)
    if args.command == "list":
        print("\n".join(p.relative_to(REPO).as_posix() for p in selected))
    else:
        for path, reason in excluded:
            print(f"{path.relative_to(REPO).as_posix()}: {reason}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
