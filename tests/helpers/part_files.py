"""The source files that hold zone code: ``coordinator.py`` and every zone part; ``automation.py`` and every engine part
(docs/zone-parts-spec.md).

Guards that read source text iterate over these, so a rule keeps covering a feature that moves out of the coordinator or
the engine.
"""

from __future__ import annotations

import re
from pathlib import Path

PACKAGE = Path(__file__).resolve().parents[2] / "custom_components" / "climate_advisor"


def _files_with(base: str) -> list[str]:
    return [
        p.name for p in sorted(PACKAGE.glob("*.py")) if re.search(rf"^class \w+\({base}\):", p.read_text("utf-8"), re.M)
    ]


def part_files() -> list[str]:
    return _files_with("ZonePart")


def zone_files() -> list[str]:
    return ["coordinator.py", *part_files()]


def engine_files() -> list[str]:
    return ["automation.py", *_files_with("EnginePart")]
