"""Issue #1775 (phase 2): the Debug tab's radiator / underfloor model group (``tests/emitter_display_1775.mjs``).

Run here when Node exists and by CI's i18n step, like ``tests/test_learning_display_1775.py``.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")
def test_emitter_debug_display_checks_pass() -> None:
    r = subprocess.run(
        ["node", str(ROOT / "tests" / "emitter_display_1775.mjs")], capture_output=True, text=True, timeout=120
    )  # noqa: S603, S607
    assert r.returncode == 0, r.stderr + r.stdout
