"""Wall-clock times on the dashboard are never shifted by the browser's zone (Issue #1982).

Occupant view: a wake time, a time-of-use start or the learned sun peak is a time of day in Home Assistant's zone.
Building it as a browser-local ``Date`` and then formatting that instant in Home Assistant's zone moves it by the
difference between the two zones (6:30 AM read as 12:30 AM). Those values go through ``CAI18N.fmt.wallTime``.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.tz_sensitive

FRONTEND = Path(__file__).resolve().parents[1] / "custom_components" / "climate_advisor" / "frontend"
_LOCAL_DATE_TO_TIME = re.compile(r"fmt\.time\(\s*new Date\(\s*\d{4}\s*,")


def test_no_browser_local_wall_clock_is_formatted_as_an_instant() -> None:
    offenders = []
    for path in sorted(FRONTEND.glob("*.js")):
        if path.name.startswith("intl-messageformat"):
            continue
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if _LOCAL_DATE_TO_TIME.search(line):
                offenders.append(f"{path.name}:{n}: {line.strip()}")
    assert offenders == [], "use CAI18N.fmt.wallTime for a time of day:\n" + "\n".join(offenders)


def test_the_sun_peak_and_tou_clock_use_wall_time() -> None:
    assert "CAI18N.fmt.wallTime(" in (FRONTEND / "nd_analysis.js").read_text(encoding="utf-8")
    assert "CAI18N.fmt.wallTime(hhmmss)" in (FRONTEND / "nd_settings.js").read_text(encoding="utf-8")
