"""The real-HA tier drops the captured output of passing test phases (#1850).

Without it the xdist controller kept every passing test's DEBUG log until the end of the run, and the nightly's
16 GB test machine was shut down near the end of the tier.
"""

from __future__ import annotations

from types import SimpleNamespace

from tests_ha.conftest import pytest_runtest_logreport

_SECTIONS = [("Captured log call", "DEBUG homeassistant ... " * 100), ("Captured stdout call", "x")]


def _report(outcome: str) -> SimpleNamespace:
    return SimpleNamespace(
        passed=outcome == "passed",
        failed=outcome == "failed",
        skipped=outcome == "skipped",
        sections=list(_SECTIONS),
    )


def test_a_passing_phase_keeps_no_captured_output() -> None:
    report = _report("passed")
    pytest_runtest_logreport(report)
    assert report.sections == []


def test_a_failing_or_skipped_phase_keeps_all_of_it() -> None:
    for outcome in ("failed", "skipped"):
        report = _report(outcome)
        pytest_runtest_logreport(report)
        assert report.sections == _SECTIONS, outcome
