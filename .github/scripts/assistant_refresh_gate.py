"""May a release-time refresh PR merge itself? (Issue #1943, owner rule 2026-12-18.)

``--kind docs`` (the README and docs refresh): every changed file is ``README.md``, the marker
``docs/docs-refresh.json``, a Markdown page under ``docs/`` or a PNG directly in ``docs/screenshots/``.

``--kind assistant`` (the assistant helper refresh, the default):

- every changed file is ``assistant_helper.py``, ``llm.py``, ``docs/assistant-helper.md``, the marker
  ``docs/assistant-refresh.json``, a test under ``tests/`` or ``tests_ha/`` whose file name contains "assistant", or a
  version-bump file (``CHANGELOG.md``, ``fix_history.jsonl``, and in ``const.py`` / ``manifest.json`` only the
  version);
- in ``assistant_helper.py`` and ``llm.py`` only the assignments listed in ``TEXT_ASSIGNMENTS`` may change, and only to
  text and data (constants, lists, dictionaries, guide entries). Every other top-level statement (imports, functions,
  classes, conditions, any other assignment) must stay as it is, in the same order. Comments and layout may change.

Neither kind may delete or rename a file. The code is compared as parsed Python (``ast``), not as diff text. Anything
the gate cannot read counts as a change (fails closed), so it must run on the Python version of ``.python-version``.

Tests in the allowlist are code that CI runs. CI's test jobs have a read-only repository token (``contents: read``) and
no stored credentials, so a changed test can fail or pass wrongly but cannot write to the repository.

Usage: ``python .github/scripts/assistant_refresh_gate.py --base origin/main --head <commit>
[--kind docs|assistant] [--reasons-file why.md]``. Writes ``allowed=true|false`` to $GITHUB_OUTPUT and prints the
verdict; exits 0 either way (non-zero only when git fails). Run it from a checkout of main, never from the workspace
the refresh agent worked in (``refresh_merge.sh``). Standard library only.
"""

from __future__ import annotations

import argparse
import ast
import difflib
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import PurePosixPath

PKG = "custom_components/climate_advisor"
ALLOWED_FILES = frozenset(
    {
        f"{PKG}/assistant_helper.py",
        f"{PKG}/llm.py",
        "docs/assistant-helper.md",
        "docs/assistant-refresh.json",
        "CHANGELOG.md",
        f"{PKG}/fix_history.jsonl",
        f"{PKG}/const.py",
        f"{PKG}/manifest.json",
    }
)
TEST_DIRS = ("tests", "tests_ha")
# The only statements a refresh PR may change by itself, and only to text and data (``is_data``).
TEXT_ASSIGNMENTS = {
    f"{PKG}/assistant_helper.py": frozenset(
        {
            "ABOUT",
            "CATEGORY_DOC_SECTIONS",
            "ENTITY_CHECK_EXCLUSIONS",
            "FEATURE_GUIDES",
            "GUIDE_EXCLUDED_ENTITIES",
            "GUIDE_EXCLUDED_SERVICES",
            "GUIDE_EXCLUDED_SETTINGS",
            "REPAIR_COVERAGE",
            "REPAIR_EXCLUSIONS",
            "SETTING_EXCLUSIONS",
            "SETUP_WARNING_COVERAGE",
            "SETUP_WARNING_EXCLUSIONS",
            "STEP_DOC_SECTIONS",
            "_NOTIFY_SWITCHES",
            "_SETPOINTS",
        }
    ),
    f"{PKG}/llm.py": frozenset({"_NOT_LEARNING_BECAUSE", "_WHO_STEERS"}),
}
DATA_CALLS = frozenset({"FeatureGuide", "GuideStep", "frozenset"})
_VERSION_LINE = re.compile(r'^VERSION\s*=\s*"[0-9A-Za-z.+-]+"\s*(#.*)?$')
_CONSTANT_NAME = re.compile(r"^_?[A-Z][A-Z0-9_]*$")
_CODING = re.compile(r"^[ \t\f]*#.*?coding[:=]")  # PEP 263: Python would read the file differently than this gate
_TOOL_NAME = re.compile(r"^climate_advisor__\w+$")

Reader = Callable[[str], str | None]


def path_allowed(path: str, kind: str = "assistant") -> bool:
    parts = PurePosixPath(path).parts
    if kind == "docs":
        if path in ("README.md", "docs/docs-refresh.json"):
            return True
        return (
            len(parts) > 1
            and parts[0] == "docs"
            and (path.endswith(".md") or (parts[1] == "screenshots" and path.endswith(".png")))
        )
    if path in ALLOWED_FILES:
        return True
    return len(parts) > 1 and parts[0] in TEST_DIRS and "assistant" in parts[-1]


def version_only(path: str, old: str | None, new: str | None) -> bool:
    """``const.py``: only the VERSION line changed; ``manifest.json``: only ``version``; other files: True."""
    if path.endswith("/const.py"):
        if old is None or new is None:
            return False
        changed = [
            line[2:] for line in difflib.ndiff(old.splitlines(), new.splitlines()) if line.startswith(("+ ", "- "))
        ]
        return all(_VERSION_LINE.match(line.strip()) for line in changed)
    if path.endswith("/manifest.json"):
        try:
            before, after = json.loads(old or ""), json.loads(new or "")
        except json.JSONDecodeError:
            return False
        if not isinstance(before, dict) or not isinstance(after, dict):
            return False
        before.pop("version", None)
        after.pop("version", None)
        return before == after
    return True


def is_data(node: ast.AST | None) -> bool:
    """Text and data only: constants, containers, named constants and the guide entry classes; nothing that runs."""
    if isinstance(node, ast.Constant):
        return True
    if isinstance(node, ast.Name):
        return bool(_CONSTANT_NAME.match(node.id))
    if isinstance(node, ast.Attribute):  # a constant of an imported module (room_balance.WHO_ROOMS)
        return isinstance(node.value, ast.Name) and bool(_CONSTANT_NAME.match(node.attr))
    if isinstance(node, ast.Tuple | ast.List | ast.Set):
        return all(is_data(item) for item in node.elts)
    if isinstance(node, ast.Dict):
        return all(key is None or is_data(key) for key in node.keys) and all(is_data(v) for v in node.values)
    if isinstance(node, ast.Starred):
        return is_data(node.value)
    if isinstance(node, ast.Call):
        return (
            isinstance(node.func, ast.Name)
            and node.func.id in DATA_CALLS
            and all(is_data(arg) for arg in node.args)
            and all(is_data(keyword.value) for keyword in node.keywords)
        )
    return False


def _label(node: ast.stmt) -> str:
    if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
        return node.name
    target = node.targets[0] if isinstance(node, ast.Assign) and len(node.targets) == 1 else None
    if isinstance(node, ast.AnnAssign):
        target = node.target
    if isinstance(target, ast.Name):
        return target.id
    return f"a top-level `{type(node).__name__}` statement"


def statements(text: str | None, text_names: frozenset[str]) -> list[tuple[str, str]] | None:
    """The module's top-level statements in order as (label, fingerprint); None when it cannot be read.

    An assignment in ``text_names`` that holds only data has a fingerprint without its value, so it may change."""
    if text is None or any(_CODING.match(line) for line in text.splitlines()[:2]):
        return None
    try:
        tree = ast.parse(text)
        out: list[tuple[str, str]] = []
        seen: dict[str, int] = {}
        for node in tree.body:
            label = _label(node)
            seen[label] = seen.get(label, 0) + 1
            if label in text_names and isinstance(node, ast.Assign | ast.AnnAssign) and is_data(node.value):
                kind = ast.dump(node.annotation) if isinstance(node, ast.AnnAssign) else ""
                fingerprint = f"data:{kind}"
            else:
                fingerprint = ast.dump(node)
            out.append((label if seen[label] == 1 else f"{label} (number {seen[label]})", fingerprint))
        names = {
            n.value
            for n in ast.walk(tree)
            if isinstance(n, ast.Constant) and isinstance(n.value, str) and _TOOL_NAME.match(n.value)
        }
    except SyntaxError, ValueError, RecursionError:
        return None
    return [*out, ("climate_advisor__* names", ", ".join(sorted(names)))]


def code_reasons(path: str, old: str | None, new: str | None) -> list[str]:
    before, after = (statements(text, TEXT_ASSIGNMENTS[path]) for text in (old, new))
    if before is None or after is None:
        return [f"`{path}` could not be read as Python"]
    was, now = dict(before), dict(after)
    reasons = [
        f"`{path}` {'adds' if key not in was else 'removes' if key not in now else 'changes'} {key}"
        for key in sorted(was.keys() | now.keys())
        if was.get(key) != now.get(key)
    ]
    if not reasons and before != after:
        reasons.append(f"`{path}` moves top-level statements")
    return reasons


def judge(
    changes: list[tuple[str, str, str | None]], read_base: Reader, read_head: Reader, kind: str = "assistant"
) -> list[str]:
    """Why the PR may not merge itself; empty when it may. ``changes``: (status letter, path, old path)."""
    reasons: list[str] = []
    for status, path, old_path in changes:
        if status not in ("A", "M"):
            what = {"D": "deletes", "R": "renames", "C": "copies"}.get(status, "changes the type of")
            reasons.append(f"it {what} `{old_path or path}`" + (f" to `{path}`" if old_path else ""))
            continue
        if not path_allowed(path, kind):
            reasons.append(f"`{path}` is outside the allowlist")
            continue
        if kind == "docs":
            continue
        old, new = read_base(path), read_head(path)
        if not version_only(path, old, new):
            reasons.append(f"`{path}` changes more than the version")
        if path in TEXT_ASSIGNMENTS:
            reasons += code_reasons(path, old, new)
    return reasons


def parse_name_status(text: str) -> list[tuple[str, str, str | None]]:
    """``git diff --name-status -M`` lines as (status letter, path, old path or None)."""
    out: list[tuple[str, str, str | None]] = []
    for line in text.splitlines():
        cols = line.split("\t")
        if len(cols) == 3:
            out.append((cols[0][:1], cols[2], cols[1]))
        elif len(cols) == 2:
            out.append((cols[0][:1], cols[1], None))
    return out


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout  # noqa: S603, S607


def _reader(rev: str) -> Reader:
    def read(path: str) -> str | None:
        done = subprocess.run(  # noqa: S603
            ["git", "show", f"{rev}:{path}"],  # noqa: S607
            capture_output=True,
            check=False,
        )
        try:
            return done.stdout.decode("utf-8") if done.returncode == 0 else None
        except UnicodeDecodeError:
            return None

    return read


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--base", required=True, help="the branch the PR merges into (e.g. origin/main)")
    parser.add_argument("--head", required=True, help="the PR's head (e.g. origin/assistant/refresh-v1.0.60)")
    parser.add_argument("--kind", choices=("assistant", "docs"), default="assistant", help="which refresh PR")
    parser.add_argument("--reasons-file", default=None, help="write the reasons here (markdown list)")
    args = parser.parse_args(argv)
    merge_base = _git("merge-base", args.base, args.head).strip()
    changes = parse_name_status(_git("diff", "--name-status", "-M", merge_base, args.head))
    reasons = judge(changes, _reader(merge_base), _reader(args.head), args.kind)
    allowed = not reasons
    print(f"allowed={'true' if allowed else 'false'}")  # noqa: T201
    for reason in reasons:
        print(f"- {reason}")  # noqa: T201
    if args.reasons_file:
        with open(args.reasons_file, "w", encoding="utf-8") as f:
            f.write("".join(f"- {r}\n" for r in reasons))
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as f:
            f.write(f"allowed={'true' if allowed else 'false'}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
