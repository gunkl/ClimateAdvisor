"""Tests that read a mutated module as text get the real file (Issue #2101).

A mutation job runs the unit tests inside mutmut's ``mutants/`` copy, where a mutated file (``classifier.py``, the
engine's files) holds every changed version of the job's functions at once. A test that reads that text (which events
does it send, who reads a setting) fails before any mutant runs, and which test fails depends on the functions of the
week. Here such a read opens the file the copy was made from; imports still run the mutated code, so behaviour tests
are not affected.
``inspect.getsource`` does not come through here: tools/mutation_tests.json leaves those files out.
"""

from __future__ import annotations

import builtins
import io
import json
import os
from collections.abc import Callable
from pathlib import Path

_LIST = Path(__file__).resolve().parent / "mutation_tests.json"
MODULES = tuple(f for files in json.loads(_LIST.read_text(encoding="utf-8"))["modules"].values() for f in files)
PACKAGE = Path("custom_components") / "climate_advisor"


def real_files(root: Path) -> dict[str, str]:
    """Mutated file to real file when ``root`` is mutmut's copy of the repository, else nothing."""
    if root.name != "mutants":
        return {}
    pairs = {str(root / PACKAGE / name): root.parent / PACKAGE / name for name in MODULES}
    return {copy: str(real) for copy, real in pairs.items() if real.is_file()}


def install(root: Path) -> Callable[[], None]:
    """Redirect reads of the mutated files (``open`` and ``Path.read_text``). Returns what undoes it."""
    real = real_files(root.resolve())
    before = (builtins.open, io.open)
    if not real:
        return lambda: None

    def opened(file, mode="r", *args, **kwargs):
        if isinstance(file, (str, os.PathLike)) and not set(mode) & set("wax+"):
            file = real.get(os.path.realpath(file), file)
        return before[1](file, mode, *args, **kwargs)

    builtins.open = io.open = opened

    def undo() -> None:
        builtins.open, io.open = before

    return undo
