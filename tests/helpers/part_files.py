"""The source files that hold zone code: ``coordinator.py`` and every zone part (docs/zone-parts-spec.md).

Guards that read source text iterate over these, so a rule keeps covering a feature that moves out of the coordinator.
"""

from __future__ import annotations

import re
from pathlib import Path

PACKAGE = Path(__file__).resolve().parents[2] / "custom_components" / "climate_advisor"


def part_files() -> list[str]:
    return [
        p.name
        for p in sorted(PACKAGE.glob("*.py"))
        if re.search(r"^class \w+\(ZonePart\):", p.read_text("utf-8"), re.M)
    ]


def zone_files() -> list[str]:
    return ["coordinator.py", *part_files()]
