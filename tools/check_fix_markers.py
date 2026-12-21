#!/usr/bin/env python3
"""Every timezone- or unit-related fix has a test that runs in the timezone / Celsius matrix (Issue #1970).

Occupant first: a timezone or temperature-unit bug is only caught again if the test that pins it runs in a zone or
unit where it can fail. The PR matrix and the nightly (``tools/tz_unit_matrix.py``) run only tests marked
``tz_sensitive`` / ``unit_sensitive``, so a fix whose test is not marked would be tested in UTC / Fahrenheit alone,
which is where the bug did not show in the first place.

The rule: a record in ``fix_history.jsonl`` tagged ``timezone`` must have at least one test file that names its issue
number (``#N`` or ``Issue N`` in the text, or ``_N`` in the file name) and carries a ``tz_sensitive`` marker (module
``pytestmark``, or on a class or function); ``unit-system`` needs ``unit_sensitive`` the same way. Both test tiers
(``tests/``, ``tests_ha/``) count. A merged record counts every issue in ``merged_from``.

Tagging is not left to memory. A record for a version NEWER than ``KEYWORD_BASELINE`` (1.0.72, the version on ``main``
when this rule was added; older history is not re-judged, so nothing is churned) whose title or scope matches a
timezone or unit keyword (``TAG_KEYWORDS``: DST, daylight saving, time zone, tz, UTC offset, midnight, date boundary,
Celsius, Fahrenheit, unit conversion, ``temp_unit`` ...) must either carry the tag (and so need a marked test) or have
its issue in ``KEYWORD_EXCLUSIONS`` with a one-line reason. A new fix therefore cannot slip past the matrix by being
recorded without ``--tag``.

The check is per file, not per function: a marker on one test in the file that names the issue is enough. It cannot
tell whether the marked test is the one that pins the fix; review does that. It can tell a fix that has no marked test
at all, which is what let a fix run only in UTC.

Add a tag when recording the fix::

    python tools/add_fix_entry.py --issue N --version X.Y.Z --title ... --scope ... --tag timezone

and mark the test (``@pytest.mark.tz_sensitive`` / ``@pytest.mark.unit_sensitive``, or a module ``pytestmark``).
When the nightly finds a failure that only shows in one combination, the fix is: fix it, mark the test, add that
combination to ``PR_MATRIX`` in ``tools/tz_unit_matrix.py`` and the PR job's matrix in ``validate.yml``.

Usage: ``python tools/check_fix_markers.py`` (exit 1 and a list of the fixes without a marked test).
"""

from __future__ import annotations

import ast
import json
import re
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
FIX_HISTORY = REPO / "custom_components" / "climate_advisor" / "fix_history.jsonl"
TEST_DIRS = ("tests", "tests_ha")

# tag on a fix_history record -> the marker its test must carry.
TAG_MARKERS: dict[str, str] = {"timezone": "tz_sensitive", "unit-system": "unit_sensitive"}

# Tags another checker owns (they need no marker here); a tag in neither dict is reported as unknown.
OTHER_TAGS: dict[str, str] = {"device-quirk": "tools/check_device_quirk_tests.py"}


# Tagging is enforced for fixes recorded AFTER this version (the version on main when the rule was added, Issue #1970).
KEYWORD_BASELINE = (1, 0, 72)

# tag -> words in a record's title or scope that say the fix is about it. Case-insensitive.
TAG_KEYWORDS: dict[str, re.Pattern[str]] = {
    "timezone": re.compile(
        r"\bDST\b|daylight[- ]saving|time[- ]?zones?|\btz\b|UTC offset|midnight|date boundary|wall[- ]clock",
        re.IGNORECASE,
    ),
    "unit-system": re.compile(
        r"celsius|(?<!\w)\u00b0C\b|fahrenheit|unit conversion|temp_unit|temperature unit|unit system",
        re.IGNORECASE,
    ),
}

# issue -> why a record that matches a keyword is NOT a timezone / unit fix that needs a marked test. One line each.
KEYWORD_EXCLUSIONS: dict[int, str] = {
    1970: "the timezone / unit matrix itself (tooling that runs the marked tests), not a fix a marked test pins",
    1973: "the device-profile registry; its Celsius thermostat profile is checked by check_device_quirk_tests.py",
}


@dataclass(frozen=True)
class SourceFile:
    """What the check needs to know about one test file."""

    path: str
    text: str
    markers: frozenset[str]


def _markers_in(source: str) -> frozenset[str]:
    """Every ``pytest.mark.<name>`` named anywhere in the file (module ``pytestmark``, class or function)."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return frozenset()
    found = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Attribute)
            and node.value.attr == "mark"
            and node.attr in TAG_MARKERS.values()
        ):
            found.add(node.attr)
    return frozenset(found)


def load_test_files(root: Path = REPO) -> list[SourceFile]:
    files = []
    for d in TEST_DIRS:
        for path in sorted((root / d).glob("test_*.py")):
            text = path.read_text(encoding="utf-8")
            files.append(SourceFile(path.relative_to(root).as_posix(), text, _markers_in(text)))
    return files


def names_issue(test_file: SourceFile, issue: int) -> bool:
    """Whether the file refers to ``issue``: ``#N`` or ``Issue N`` in its text, or ``_N`` ending its file name."""
    if re.search(rf"(?:#|\b[Ii]ssues? )\s*{issue}(?!\d)", test_file.text):
        return True
    return bool(re.search(rf"_{issue}(?:_[a-z0-9]+)*\.py$", test_file.path))


def tagged_issues(records: Iterable[dict]) -> dict[int, set[str]]:
    """issue number -> the tags on its fix record(s); a merged record tags every issue it merged."""
    out: dict[int, set[str]] = {}
    for rec in records:
        tags = {t for t in rec.get("tags", []) if isinstance(t, str)}
        if not tags:
            continue
        for number in {rec.get("issue"), *rec.get("merged_from", [])}:
            if isinstance(number, int):
                out.setdefault(number, set()).update(tags)
    return out


def _version(text: object) -> tuple[int, ...]:
    """``"1.0.74"`` -> ``(1, 0, 74)``; an unreadable version counts as the oldest (not judged)."""
    try:
        return tuple(int(part) for part in str(text).split("."))
    except ValueError:
        return (0,)


def untagged_keyword_fixes(records: Iterable[dict]) -> list[str]:
    """Problems for records newer than the baseline that match a keyword but carry no tag and no exclusion."""
    problems = []
    for rec in records:
        if _version(rec.get("version_fixed")) <= KEYWORD_BASELINE:
            continue
        issues = {rec.get("issue"), *rec.get("merged_from", [])}
        if issues & set(KEYWORD_EXCLUSIONS):
            continue
        text = f"{rec.get('title', '')} {rec.get('scope_covered', '')}"
        have = {t for t in rec.get("tags", []) if isinstance(t, str)}
        for tag, pattern in sorted(TAG_KEYWORDS.items()):
            if tag not in have and pattern.search(text):
                problems.append(
                    f"#{rec.get('issue')} (v{rec.get('version_fixed')}) mentions {pattern.search(text).group(0)!r} "
                    f"but is not tagged {tag!r}: record it with --tag {tag} and mark its test, or add the issue "
                    f"to KEYWORD_EXCLUSIONS in tools/check_fix_markers.py with a one-line reason"
                )
    return problems


def check(records: Iterable[dict], test_files: list[SourceFile]) -> list[str]:
    """The problems found: an unknown tag, a tagged fix with no marked test, or a keyword fix left untagged."""
    records = list(records)
    problems = untagged_keyword_fixes(records)
    for issue, tags in sorted(tagged_issues(records).items()):
        for tag in sorted(tags):
            marker = TAG_MARKERS.get(tag)
            if tag in OTHER_TAGS:
                continue
            if marker is None:
                problems.append(
                    f"#{issue}: unknown fix tag {tag!r} (known: {', '.join(sorted({*TAG_MARKERS, *OTHER_TAGS}))})"
                )
            elif not any(marker in f.markers and names_issue(f, issue) for f in test_files):
                problems.append(
                    f"#{issue} is tagged {tag!r} but no test file that names it carries @pytest.mark.{marker}: "
                    f"mark its test (module pytestmark, class or function) so the {tag} matrix runs it"
                )
    return problems


def read_records(path: Path = FIX_HISTORY) -> list[dict]:
    records = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            records.append(json.loads(line))
    return records


def main() -> int:
    problems = check(read_records(), load_test_files())
    for problem in problems:
        print(f"error: {problem}", file=sys.stderr)
    if problems:
        print(
            f"{len(problems)} timezone / unit fix(es) without a marked test (tools/check_fix_markers.py)",
            file=sys.stderr,
        )
        return 1
    n = len(tagged_issues(read_records()))
    print(f"timezone / unit fixes: all {n} tagged issue(s) have a marked test")
    return 0


if __name__ == "__main__":
    sys.exit(main())
