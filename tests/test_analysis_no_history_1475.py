"""Analysis > How it ran with no history yet says so (``analysis_no_history_1475.mjs`` on the shipped script)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")
def test_a_day_without_history_shows_no_text_keys() -> None:
    script = Path(__file__).with_name("analysis_no_history_1475.mjs")
    r = subprocess.run(["node", str(script)], capture_output=True, text=True, timeout=120)  # noqa: S603, S607
    assert r.returncode == 0, r.stderr + r.stdout
