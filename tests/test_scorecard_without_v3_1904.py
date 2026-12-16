"""Issue #1904: the "How each model has scored" table when v3 is turned off or ran for only part of the window.

Occupant view: with v3 off, the table and its verdict used to compare the Standard model (v4) against a v3 that made no
predictions, so every row read "not scored yet" (or was judged on a few old v3 points) and the verdict said v4 beat
both in 0 rows. Now a row without v3 predictions is judged against "no change" only, a row with some v3 predictions is
compared with v3 only over those points (when there are enough of them), and the summary says how many scored rows
had v3 (``with_v3``). The verdict wording is checked in Node (``tests/scorecard_without_v3_1904.mjs``).
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from custom_components.climate_advisor.const import SCORECARD_MIN_N
from tests.test_live_scorecard_1492 import _card, _rows, _v3

ROOT = Path(__file__).resolve().parent.parent


def test_v3_off_rows_are_scored_against_no_change_only(tmp_path: Path) -> None:
    card, summary = _card(tmp_path, chart_rows=_rows(pred_offset=None), v3_running=False)
    row = card[("heating", "12h")]
    assert row["v3_state"] == "off" and row["v3"] is None and row["n_v3"] == 0
    assert row["scored"] is True and row["beats_v3"] is None
    assert row["beats_flat"] is True and row["bias_ok"] is True
    assert row["pass"] is True  # v4 beats "no change" within the bias limit: no v3 win needed
    assert "v3 is not running (neither the main nor the comparison engine)" in row["reasons"]  # a note, not a failure
    assert summary["with_v3"] == 0
    assert summary["scored"] == sum(1 for r in card.values() if r["scored"]) > 0
    assert summary["passed"] == sum(1 for r in card.values() if r["pass"]) > 0


def test_partial_v3_is_compared_only_over_its_own_points(tmp_path: Path) -> None:
    # v3 ran for the last 10 days only (1.0 F off); v4 (0.2 F off) for all 30.
    card, summary = _card(tmp_path, chart_rows=_rows(pred_offset=None), v3_archive=_v3(tmp_path / "v3", days=10.0))
    row = card[("heating", "12h")]
    assert row["v3_state"] == "ok" and row["v3"] == pytest.approx(1.0)
    assert SCORECARD_MIN_N <= row["n_v3"] < row["n"]  # v4 and "no change" over the whole window, v3 over its points
    assert row["n"] > 20 * 48  # more than the 10 v3 days: the v4-only days are no longer dropped
    assert row["beats_v3"] is True and row["pass"] is True
    assert summary["with_v3"] == sum(1 for r in card.values() if r["scored"] and r["beats_v3"] is not None) > 0


def test_v3_turned_off_ignores_its_older_predictions(tmp_path: Path) -> None:
    """The owner turned v3 off part-way through the 30 days: the table must not keep comparing against it."""
    card, summary = _card(
        tmp_path, chart_rows=_rows(pred_offset=None), v3_archive=_v3(tmp_path / "v3", days=10.0), v3_running=False
    )
    row = card[("heating", "12h")]
    assert row["v3_state"] == "off" and row["v3"] is None and row["n_v3"] == 0 and row["beats_v3"] is None
    assert row["scored"] is True and row["pass"] is True
    assert summary["with_v3"] == 0
    assert all(r["beats_v3"] is None and r["n_v3"] == 0 for r in card.values())


def test_too_few_v3_points_leave_v3_out_of_the_judgement(tmp_path: Path) -> None:
    # v3 left only one day of predictions in the window, fewer than a row needs: judged against "no change" only.
    card, summary = _card(tmp_path, chart_rows=_rows(pred_offset=None), v3_archive=_v3(tmp_path / "v3", days=1.0))
    row = card[("heating", "12h")]
    assert 0 < row["n_v3"] < SCORECARD_MIN_N
    assert row["v3"] is not None and row["beats_v3"] is None
    assert row["scored"] is True and row["pass"] is True
    assert summary["with_v3"] == 0


def test_a_v3_loss_still_fails_a_row_where_v3_ran(tmp_path: Path) -> None:
    card, _ = _card(tmp_path, chart_rows=_rows(pred_offset=None), v3_archive=_v3(tmp_path / "v3", bias=0.05))
    row = card[("heating", "12h")]
    assert row["beats_v3"] is False and row["pass"] is False
    assert "The Standard model is no better than v3" in row["reasons"]


def test_scored_counts_only_rows_with_a_real_score(tmp_path: Path) -> None:
    """The owner's "0 of 4 scored rows (4 not scored yet)": 8 rows, 4 heating ones scored, 4 summer ones empty."""
    card, summary = _card(tmp_path, chart_rows=_rows(pred_offset=None), v3_running=False)
    assert summary["total"] == len(card) == 8
    unscored = [r for r in card.values() if not r["scored"]]
    assert summary["scored"] + len(unscored) == summary["total"]
    assert all(r["n"] < SCORECARD_MIN_N for r in unscored)
    assert summary["scored"] == 4 and all(r["season"] == "summer" for r in unscored)


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")
def test_verdict_and_debug_line_wording_checks_pass() -> None:
    r = subprocess.run(
        ["node", str(ROOT / "tests" / "scorecard_without_v3_1904.mjs")], capture_output=True, text=True, timeout=120
    )  # noqa: S603, S607
    assert r.returncode == 0, r.stderr + r.stdout
