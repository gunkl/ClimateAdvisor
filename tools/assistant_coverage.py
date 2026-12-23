"""What a release range added that Home Assistant's assistant should know about, and what covers each (Issue #1943).

For the release-time assistant refresh (``.github/workflows/docs-refresh.yml``, job ``assistant``). Lists the settings,
entities, services, repair notices and setup warnings added between two git revisions, and for each one what covers it
on the working tree: the feature guide(s) of ``assistant_helper.FEATURE_GUIDES`` (and the ``describe_zone`` fields
named like that guide, from the field table in ``docs/assistant-helper.md``), the ``check_setup`` coverage list, or an
exclusion with its reason; then those guides' example questions. "NOT COVERED" marks an item nothing covers. It only
reports: the agent judges each item.

Usage (from the repository root):
    python tools/assistant_coverage.py --base v1.0.54 --head v1.0.58 [--out report.md]

``--head`` defaults to the working tree. Needs the unit-test environment (``uv sync --only-group test``): it imports
``assistant_helper`` with the Home Assistant stubs.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent
PKG = "custom_components/climate_advisor"
STRINGS = f"{PKG}/strings.json"
SERVICES = f"{PKG}/services.yaml"
HELPER_DOC = "docs/assistant-helper.md"
NOT_COVERED = "NOT COVERED"
# Field-name words too common to tie a describe_zone field to a guide.
_GENERIC_WORDS = frozenset(
    {"air", "sensor", "in", "by", "the", "now", "today", "tomorrow", "high", "low", "zone", "away"}
)

Reader = Callable[[str], str | None]


@dataclass(frozen=True)
class Item:
    kind: str  # setting, entity, service, repair, setup warning
    key: str
    covered_by: str  # what covers it, or NOT_COVERED

    @property
    def covered(self) -> bool:
        return self.covered_by != NOT_COVERED


def _flatten(node: Any, prefix: str, out: dict[str, str]) -> dict[str, str]:
    if isinstance(node, dict):
        for k, v in node.items():
            _flatten(v, f"{prefix}.{k}" if prefix else k, out)
    elif isinstance(node, str):
        out[prefix] = node
    return out


def inventory(strings_text: str | None, services_text: str | None, ah: ModuleType) -> dict[str, set[str]]:
    """Every setting, entity (``<platform>.<key>``), service, repair notice and setup warning one revision has."""
    strings: dict[str, Any] = json.loads(strings_text) if strings_text else {}
    services = yaml.safe_load(services_text) if services_text else None
    texts = _flatten(strings, ah.DOMAIN_PREFIX.rstrip("."), {})
    return {
        # the forms' fields (every CONFIG_METADATA key has one), so an older revision is read from its own files
        "setting": set(ah.form_fields(texts)) - set(ah.SETTING_EXCLUSIONS),
        "entity": {f"{p}.{k}" for p, body in strings.get("entity", {}).items() for k in body},
        "service": set(services or {}),
        "repair": set(strings.get("issues", {})),
        "setup warning": set(strings.get("config", {}).get("error", {}))
        | set(strings.get("options", {}).get("error", {})),
    }


def describe_fields(doc_text: str) -> list[str]:
    """The ``describe_zone`` fields documented in the "describe_zone fields" table of docs/assistant-helper.md."""
    section = doc_text.split("## describe_zone fields", 1)[-1].split("\n## ", 1)[0] if doc_text else ""
    fields: list[str] = []
    for line in section.splitlines():
        cells = line.split("|")
        if len(cells) > 2 and line.startswith("|"):
            fields += [f for f in re.findall(r"`([a-z_]+)`", cells[1]) if f not in fields]
    return fields


def fields_for_guide(guide_id: str, fields: Iterable[str]) -> list[str]:
    """describe_zone fields whose name shares a word with the guide's id (a hint for the agent, not a verdict)."""
    words = set(guide_id.split("_")) - _GENERIC_WORDS
    return [f for f in fields if words & (set(f.split("_")) - _GENERIC_WORDS)]


def _guides_text(guide_ids: list[str], fields: list[str]) -> str:
    parts = []
    for gid in guide_ids:
        hint = fields_for_guide(gid, fields)
        parts.append(f"guide {gid}" + (f" (describe_zone: {', '.join(hint)})" if hint else ""))
    return "; ".join(parts)


def coverage(kind: str, key: str, ah: ModuleType, fields: list[str]) -> str:
    """What covers one item on the working tree, or NOT_COVERED."""
    guides = ah.FEATURE_GUIDES
    if kind == "setting":
        found = ah.guides_for_setting(key)
        excluded = ah.GUIDE_EXCLUDED_SETTINGS.get(key) or ah.SETTING_EXCLUSIONS.get(key)
    elif kind == "entity":
        found = [gid for gid, g in guides.items() if key in g.entities]
        excluded = ah.GUIDE_EXCLUDED_ENTITIES.get(key)
    elif kind == "service":
        found = [gid for gid, g in guides.items() if key in g.services]
        excluded = ah.GUIDE_EXCLUDED_SERVICES.get(key)
    elif kind == "repair":
        found = []
        covered = ah.REPAIR_COVERAGE.get(key)
        excluded = f"check_setup: {covered}" if covered else ah.REPAIR_EXCLUSIONS.get(key)
    else:
        found = []
        covered = ah.SETUP_WARNING_COVERAGE.get(key)
        excluded = f"check_setup: {covered}" if covered else ah.SETUP_WARNING_EXCLUSIONS.get(key)
    if found:
        return _guides_text(found, fields)
    if excluded:
        return excluded if excluded.startswith("check_setup") else f"excluded: {excluded}"
    return NOT_COVERED


def added_items(
    base: Mapping[str, set[str]], head: Mapping[str, set[str]], now: Mapping[str, set[str]], ah: ModuleType, doc: str
) -> list[Item]:
    """Items in ``head`` but not in ``base``, with what covers each on the working tree (``now``)."""
    fields = describe_fields(doc)
    items = []
    for kind in head:
        for key in sorted(head[kind] - base.get(kind, set())):
            covered_by = coverage(kind, key, ah, fields) if key in now.get(kind, set()) else "gone from main"
            items.append(Item(kind, key, covered_by))
    return items


def question_lines(items: Iterable[Item], ah: ModuleType, texts: Mapping[str, str]) -> list[str]:
    """For each guide that covers an added item: its example questions, and any that find something else first."""
    named = " ".join(i.covered_by for i in items)
    lines = []
    for gid, guide in ah.FEATURE_GUIDES.items():
        if not re.search(rf"\bguide {gid}\b", named):
            continue
        lost = []
        for question in guide.questions:
            found = ah.resolve_query(question, texts)
            own = found.items[:1] == (gid,) or (found.kind == "setting" and found.items[0] in guide.settings)
            if not own:
                lost.append(question)
        asked = "; ".join(guide.questions) or "NO QUESTIONS"
        lines.append(f"- {gid}: {asked}" + (f" | FINDS SOMETHING ELSE: {'; '.join(lost)}" if lost else ""))
    return lines


def report(items: list[Item], base: str, head: str, doc: str, questions: Iterable[str] = ()) -> str:
    lines = [f"# Assistant coverage: what {base}..{head} added", ""]
    if not items:
        lines.append("Nothing added: no new setting, entity, service, repair notice or setup warning.")
    for item in items:
        lines.append(f"- {item.kind} `{item.key}`: {item.covered_by}")
    missing = sum(not i.covered for i in items)
    lines += ["", f"{len(items)} added, {missing} {NOT_COVERED.lower()}."]
    if questions := list(questions):
        lines += ["", "Example questions of those guides (would people ask it another way? add it):", *questions]
    lines += ["", "describe_zone fields (docs/assistant-helper.md): " + ", ".join(describe_fields(doc))]
    return "\n".join(lines) + "\n"


def git_reader(rev: str | None) -> Reader:
    """Reads a file at ``rev`` (None: the working tree); None when it does not exist there."""

    def read(path: str) -> str | None:
        if rev is None:
            file = ROOT / path
            return file.read_text(encoding="utf-8") if file.is_file() else None
        done = subprocess.run(  # noqa: S603
            ["git", "show", f"{rev}:{path}"],  # noqa: S607
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        return done.stdout if done.returncode == 0 else None

    return read


def load_helper() -> ModuleType:
    """``assistant_helper`` from the working tree, with the Home Assistant stubs the unit tests use."""
    sys.path.insert(0, str(ROOT))
    from tools.sim_harness.ha_stubs import install_ha_stubs

    install_ha_stubs()
    from custom_components.climate_advisor import assistant_helper

    return assistant_helper


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--base", required=True, help="revision before the range (the last covered release tag)")
    parser.add_argument("--head", default=None, help="revision at the end of the range (default: the working tree)")
    parser.add_argument("--out", type=Path, default=None, help="write the report here instead of printing it")
    args = parser.parse_args(argv)
    ah = load_helper()
    now_read, base_read, head_read = git_reader(None), git_reader(args.base), git_reader(args.head)
    if base_read(STRINGS) is None:
        parser.error(f"{STRINGS} not found at {args.base}")
    base = inventory(base_read(STRINGS), base_read(SERVICES), ah)
    head = inventory(head_read(STRINGS), head_read(SERVICES), ah)
    now = inventory(now_read(STRINGS), now_read(SERVICES), ah)
    doc = now_read(HELPER_DOC) or ""
    items = added_items(base, head, now, ah, doc)
    texts = _flatten(json.loads(now_read(STRINGS) or "{}"), ah.DOMAIN_PREFIX.rstrip("."), {})
    text = report(items, args.base, args.head or "main", doc, question_lines(items, ah, texts))
    if args.out:
        args.out.write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
