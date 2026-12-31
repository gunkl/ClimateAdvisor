"""The source files that hold zone code (``coordinator.py`` and every zone part, docs/zone-parts-spec.md) and those that
hold engine code (``automation.py`` and what was taken out of it).

Guards that read source text iterate over these, so a rule keeps covering a feature that moves out of either.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
PACKAGE = _REPO / "custom_components" / "climate_advisor"


def part_files() -> list[str]:
    return [
        p.name
        for p in sorted(PACKAGE.glob("*.py"))
        if re.search(r"^class \w+\(ZonePart\):", p.read_text("utf-8"), re.M)
    ]


def zone_files() -> list[str]:
    return ["coordinator.py", *part_files()]


def engine_files() -> list[str]:
    """automation.py first, then every file that took code out of it (``tools/mutation_tests.json``, the one list)."""
    listed = json.loads((_REPO / "tools" / "mutation_tests.json").read_text(encoding="utf-8"))
    return list(listed["modules"]["automation"])
