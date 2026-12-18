"""May the release-time assistant refresh PR merge itself? (Issue #1943, owner rule 2026-12-18.)

Only when its whole diff stays inside the allowlist and leaves the owner's one-way doors alone:

- every changed file is ``assistant_helper.py``, ``llm.py``, ``docs/assistant-helper.md``, the marker
  ``docs/assistant-refresh.json``, a test under ``tests/`` or ``tests_ha/`` whose file name contains "assistant", or a
  version-bump file (``CHANGELOG.md``, ``fix_history.jsonl``, and in ``const.py`` / ``manifest.json`` only the
  version); no file is deleted or renamed;
- in ``llm.py`` and ``assistant_helper.py`` nothing changes in: which tool classes exist and their ``name`` and
  ``parameters``, their ``async_call`` (what each tool sends back), the set of ``climate_advisor__*`` names, any
  ``API_*`` or ``PROMPT_*`` value, ``async_get_tools``, and the redaction code (``_scrubbed``, ``is_secret_setting``,
  ``shown_value``, ``redact``, ``secret_strings``, ``scrub`` and their constants).

The code is compared as parsed Python (``ast``), not as diff text, so a change in a multi-line prompt or inside a
protected function is caught wherever it is. Anything it cannot read counts as a change (fails closed).

Usage: ``python3 .github/scripts/assistant_refresh_gate.py --base origin/main --head origin/assistant/refresh-v1.0.60
[--reasons-file why.md]``. Writes ``allowed=true|false`` to $GITHUB_OUTPUT and prints the verdict; exits 0 either way
(non-zero only when git fails). Standard library only.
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
CODE_FILES = (f"{PKG}/llm.py", f"{PKG}/assistant_helper.py")
REDACTION = frozenset(
    {
        "_scrubbed",
        "is_secret_setting",
        "json_value",
        "_is_set",
        "shown_value",
        "redact",
        "secret_strings",
        "scrub",
        "SECRET_KEY_PARTS",
        "SHOWN_SET",
        "SHOWN_NOT_SET",
        "REDACTED_TEXT",
        "_MIN_SCRUB_LEN",
    }
)
_VERSION_LINE = re.compile(r'^VERSION\s*(:[^=]*)?=\s*"[^"]*"\s*(#.*)?$')
_TOOL_NAME = re.compile(r"^climate_advisor__\w+$")

Reader = Callable[[str], str | None]


def path_allowed(path: str) -> bool:
    if path in ALLOWED_FILES:
        return True
    parts = PurePosixPath(path).parts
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


def _is_tool_class(node: ast.ClassDef) -> bool:
    return any(
        (isinstance(b, ast.Name) and b.id == "Tool") or (isinstance(b, ast.Attribute) and b.attr == "Tool")
        for b in node.bases
    )


def _assigned_name(node: ast.stmt) -> str | None:
    if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
        return node.targets[0].id
    if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
        return node.target.id
    return None


def protected_parts(text: str | None) -> dict[str, str] | None:
    """The one-way-door parts of a module, each as its parsed form; None when it cannot be parsed."""
    if text is None:
        return {}
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return None
    parts: dict[str, str] = {}
    for node in tree.body:
        name = _assigned_name(node)
        if name is not None and (name.startswith(("API_", "PROMPT_")) or name in REDACTION):
            parts[name] = ast.dump(node)
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and (
            node.name == "async_get_tools" or node.name in REDACTION
        ):
            parts[node.name] = ast.dump(node)
        elif isinstance(node, ast.ClassDef) and _is_tool_class(node):
            parts[f"tool class {node.name}"] = "exists"
            for item in node.body:
                attr = _assigned_name(item)
                if attr in ("name", "parameters"):
                    parts[f"{node.name}.{attr}"] = ast.dump(item)
                elif isinstance(item, ast.FunctionDef | ast.AsyncFunctionDef) and item.name == "async_call":
                    parts[f"{node.name}.async_call"] = ast.dump(item)
    names = sorted(
        {
            n.value
            for n in ast.walk(tree)
            if isinstance(n, ast.Constant) and isinstance(n.value, str) and _TOOL_NAME.match(n.value)
        }
    )
    parts["climate_advisor__* names"] = ", ".join(names)
    return parts


def judge(changes: list[tuple[str, str, str | None]], read_base: Reader, read_head: Reader) -> list[str]:
    """Why the PR may not merge itself; empty when it may. ``changes``: (status letter, path, old path)."""
    reasons: list[str] = []
    for status, path, old_path in changes:
        if status not in ("A", "M"):
            what = {"D": "deletes", "R": "renames", "C": "copies"}.get(status, "changes the type of")
            reasons.append(f"it {what} `{old_path or path}`" + (f" to `{path}`" if old_path else ""))
            continue
        if not path_allowed(path):
            reasons.append(f"`{path}` is outside the allowlist")
            continue
        old, new = read_base(path), read_head(path)
        if not version_only(path, old, new):
            reasons.append(f"`{path}` changes more than the version")
        if path in CODE_FILES:
            before, after = protected_parts(old), protected_parts(new)
            if before is None or after is None:
                reasons.append(f"`{path}` could not be read as Python")
                continue
            for key in sorted(set(before) | set(after)):
                if before.get(key) != after.get(key):
                    verb = "adds" if key not in before else "removes" if key not in after else "changes"
                    reasons.append(f"`{path}` {verb} {key}")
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
            text=True,
            check=False,
        )
        return done.stdout if done.returncode == 0 else None

    return read


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--base", required=True, help="the branch the PR merges into (e.g. origin/main)")
    parser.add_argument("--head", required=True, help="the PR's head (e.g. origin/assistant/refresh-v1.0.60)")
    parser.add_argument("--reasons-file", default=None, help="write the reasons here (markdown list)")
    args = parser.parse_args(argv)
    merge_base = _git("merge-base", args.base, args.head).strip()
    changes = parse_name_status(_git("diff", "--name-status", "-M", merge_base, args.head))
    reasons = judge(changes, _reader(merge_base), _reader(args.head))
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
