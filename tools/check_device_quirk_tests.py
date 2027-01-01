#!/usr/bin/env python3
"""CI check (Issue #1973): every device-quirk fix has a test that uses a device profile.

A fix-history entry (``custom_components/climate_advisor/fix_history.jsonl``) that was caused by how a specific
device behaves carries the tag ``"device-quirk"`` (``tools/add_fix_entry.py --tag device-quirk``, the same ``tags``
list the timezone and unit tags use, ``tools/check_fix_markers.py``). For each such entry this check fails unless
there is a test file that mentions the issue number AND names a registered device profile
(``tools/sim_harness/device_profiles.py``): a Python file under ``tests/`` or ``tests_ha/``, or a simulation scenario
under ``tools/simulations/``.

Tagging is not left to memory. A record for a version NEWER than ``KEYWORD_BASELINE`` (1.0.72, the version on ``main``
when this rule was added; older history is not re-judged) whose title or scope matches a device keyword
(``DEVICE_KEYWORDS``: a thermostat or fan brand or protocol, a setpoint echo or read-back, a missing ``hvac_action``, a
fan mode name, ``min_temp`` / ``max_temp``, rounding, unavailable ...) must either carry the tag or have its issue in
``KEYWORD_EXCLUSIONS`` with a one-line reason.

A new quirk bug therefore cannot be closed with only an ad-hoc fake: it adds or extends a profile and a test that
uses it. Exit 0 = clean, 1 = problems (listed).
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
HISTORY = REPO / "custom_components" / "climate_advisor" / "fix_history.jsonl"
TEST_GLOBS = ("tests/**/*.py", "tests_ha/**/*.py", "tools/simulations/**/*.json")
TAG = "device-quirk"

# Tagging is enforced for fixes recorded AFTER this version (the version on main when the rule was added).
KEYWORD_BASELINE = (1, 0, 72)

# Words in a record's title or scope that say the fix is about how a device behaves. Case-insensitive.
DEVICE_KEYWORDS = re.compile(
    r"\bsensi\b|honeywell|ecobee|\bnest\b|netatmo|homekit|z-?wave|zigbee|setpoint echo|late echo|read-?back"
    r"|hvac_action|fan[_ ]modes?\b|min_temp|max_temp|rounding|rounds? (?:up|down)|\bunavailable\b|thermostat quirk",
    re.IGNORECASE,
)

# issue -> why a record that matches a keyword is NOT a device-quirk fix that needs a profile test. One line each.
KEYWORD_EXCLUSIONS: dict[int, str] = {
    1973: "the device-profile registry and this check themselves, not a fix for one device",
    1983: "the takeover wait of the zone's source router: any thermostat can go unavailable, no device behaves oddly",
    2173: "Home Assistant skips any unavailable entity in a service call, whatever the thermostat",
}


def _version(text: object) -> tuple[int, ...]:
    """``"1.0.74"`` -> ``(1, 0, 74)``; an unreadable version counts as the oldest (not judged)."""
    try:
        return tuple(int(part) for part in str(text).split("."))
    except ValueError:
        return (0,)


def _records(history: Path = HISTORY) -> list[dict]:
    out: list[dict] = []
    for line in history.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue  # the history's own tests report a malformed line
        if isinstance(rec, dict):
            out.append(rec)
    return out


def _is_tagged(rec: dict) -> bool:
    tags = rec.get("tags")
    return isinstance(tags, list) and TAG in tags


def tagged_records(history: Path = HISTORY) -> list[dict]:
    return [rec for rec in _records(history) if _is_tagged(rec)]


def _profile_test_files(repo: Path) -> dict[Path, str]:
    files: dict[Path, str] = {}
    for pattern in TEST_GLOBS:
        for path in repo.glob(pattern):
            if path.is_file():
                files[path] = path.read_text(encoding="utf-8", errors="replace")
    return files


def uses_profile(text: str, profile: str) -> bool:
    """The file names the profile as a string literal (a profile list, a scenario key, a parametrize value)."""
    return re.search(rf"[\"']{re.escape(profile)}[\"']", text) is not None


def mentions_issue(path: Path, text: str, issue: int) -> bool:
    pattern = rf"(?<![\d.]){issue}(?!\d|\.\d)"
    return re.search(pattern, path.name) is not None or re.search(pattern, text) is not None


def untagged_keyword_fixes(records: list[dict]) -> list[str]:
    """Problems for records newer than the baseline that match a device keyword but carry no tag and no exclusion."""
    problems = []
    for rec in records:
        if _version(rec.get("version_fixed")) <= KEYWORD_BASELINE or _is_tagged(rec):
            continue
        issues = {rec.get("issue"), *rec.get("merged_from", [])}
        if issues & set(KEYWORD_EXCLUSIONS):
            continue
        found = DEVICE_KEYWORDS.search(f"{rec.get('title', '')} {rec.get('scope_covered', '')}")
        if found:
            problems.append(
                f"#{rec.get('issue')} (v{rec.get('version_fixed')}) mentions {found.group(0)!r} but is not tagged "
                f"{TAG!r}: record it with --tag {TAG} and add a profile test, or add the issue to "
                "KEYWORD_EXCLUSIONS in tools/check_device_quirk_tests.py with a one-line reason"
            )
    return problems


def check(repo: Path = REPO, history: Path | None = None) -> list[str]:
    sys.path.insert(0, str(repo))
    from tools.sim_harness.device_profiles import PROFILES  # noqa: PLC0415

    records = _records(history or repo / "custom_components" / "climate_advisor" / "fix_history.jsonl")
    problems = untagged_keyword_fixes(records)
    files = _profile_test_files(repo)
    for rec in records:
        if not _is_tagged(rec):
            continue
        issue = rec.get("issue")
        if not any(
            mentions_issue(path, text, issue) and any(uses_profile(text, name) for name in PROFILES)
            for path, text in files.items()
        ):
            problems.append(
                f"#{issue}: no test mentions the issue number and uses a registered device profile "
                f"({', '.join(sorted(PROFILES))}) in tests/, tests_ha/ or tools/simulations/"
            )
    return problems


def main() -> int:
    problems = check()
    if problems:
        print("Device-quirk fixes without a profile test (Issue #1973):", file=sys.stderr)
        for line in problems:
            print(f"  - {line}", file=sys.stderr)
        return 1
    print(f"device-quirk check: {len(tagged_records())} tagged fix(es), all have a profile test")
    return 0


if __name__ == "__main__":
    sys.exit(main())
