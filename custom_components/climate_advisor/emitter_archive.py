"""Stored files of the radiator / underfloor model in shadow (Issue #1775, phase 2).

Shadow data only: nothing in a decision path reads these files. They exist so the model's forecasts can be scored
against what the house then did (``emitter_scores``) before anyone is offered the model as a choice.

Two entry-scoped files, written only for a zone whose ``heating_system`` is radiators or underfloor (a forced-air zone
never creates them), and deleted with the zone (both are in ``const.ENTRY_SCOPED_FILES``):

* ``EmitterArchive``: what the model said 1/4/12/24 h ahead for the reading Climate Advisor uses (``"_ca"``), the same
  first-write-wins format, gap fill, retention and persistence contract as ``V4Archive`` (it is one, with its own file),
  so the same scoring code reads it.
* ``EmitterModelStore``: the fitted model, the two live filter states (hidden mass and emitter heat), the last fit's
  record and the running scores, in ``climate_advisor_emitter_model_<entry_id>.json``::

      {"v": 1, "model": <the fitted model as a dict> | null, "mass_f": 66.2 | null, "emitter_f": 3.1 | null,
       "state_at": iso | null, "last_fit": {"at", "reason", "seconds", "ok"} | null, "last_fit_error": str | null,
       "fit_attempt_at": iso | null, "scores": <emitter_scores.compute(...)> | null,
       "runs": [<emitter_runs.build_run(...)>, ...], "overshoot": {"k_raw", "n", "model"} | null,
       "early_stop": {"ewma_abs_f", "n", "last_f"} | null}

  ``runs`` / ``overshoot`` / ``early_stop`` (Issue #1956, owner decision: in this file, no new one) are the observed
  heating runs (the last ``emitter_runs.RUNS_MAX`` of ``RUNS_MAX_DAYS`` days) and the two learned numbers. An older
  release ignores them and drops them on its next save (the owner accepted that); a malformed block reads as empty.

  Every key is read with ``.get``; ``v`` is written and never checked, so a later release may add keys (an older one
  ignores them and drops them on its next save). A missing, corrupt or odd file means "no model": the first fit runs.
  Never part of the learning file (a rollback to a release that does not know the file simply ignores it).

Persistence contract as ``V4ModelStore``: blocking ``load`` / ``save`` (callers use the executor), atomic tempfile +
``os.replace``, 0o600 on non-Windows, and neither method raises.
"""

from __future__ import annotations

import contextlib
import json
import logging
import math
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

from . import emitter_runs
from .const import EMITTER_ARCHIVE_FILE, EMITTER_ARCHIVE_LEADS, EMITTER_MODEL_FILE, V4_ARCHIVE_MAX_DAYS
from .storage_paths import resolve_entry_scoped_path
from .v4_archive import V4Archive

_LOGGER = logging.getLogger(__name__)
_FORMAT_VERSION = 1


class EmitterArchive(V4Archive):
    """What the radiator / underfloor model said 1/4/12/24 h ahead for the reading Climate Advisor uses.

    Same format as ``V4Archive`` / ``V3Archive`` in its own entry-scoped ``EMITTER_ARCHIVE_FILE``; one stored line,
    ``"_ca"`` (the model's primary node is the stitched Climate Advisor reading). Record-only: no decision reads it.
    """

    def __init__(self, config_dir: Path, max_days: int = V4_ARCHIVE_MAX_DAYS, entry_id: str = "") -> None:
        super().__init__(
            config_dir,
            max_days,
            entry_id,
            leads=EMITTER_ARCHIVE_LEADS,
            path=resolve_entry_scoped_path(config_dir, EMITTER_ARCHIVE_FILE, entry_id),
        )


def _opt_float(raw: object) -> float | None:
    return float(raw) if isinstance(raw, int | float) and not isinstance(raw, bool) and math.isfinite(raw) else None


class EmitterModelStore:
    """The fitted emitter model, its filter states and its scores, in their own entry-scoped file."""

    def __init__(self, config_dir: Path, entry_id: str = "") -> None:
        self._path = resolve_entry_scoped_path(config_dir, EMITTER_MODEL_FILE, entry_id)
        self.model: dict[str, Any] | None = None
        self.mass_f: float | None = None
        self.emitter_f: float | None = None
        self.state_at: str | None = None
        self.last_fit: dict[str, Any] | None = None
        self.last_fit_error: str | None = None
        self.fit_attempt_at: str | None = None
        self.scores: dict[str, Any] | None = None
        # Issue #1956: observed heating runs and what was learned from them (emitter_runs)
        self.runs: list[dict[str, Any]] = []
        self.overshoot: dict[str, Any] | None = None
        self.early_stop: dict[str, Any] | None = None
        self.dirty = False

    def _reset(self) -> None:
        self.model = self.mass_f = self.emitter_f = self.state_at = None
        self.last_fit = self.last_fit_error = self.fit_attempt_at = self.scores = None
        self.runs = []
        self.overshoot = self.early_stop = None
        self.dirty = False

    def add_run(self, record: dict[str, Any], now_ts: float) -> None:
        """Append one observed run (kept: the last ``RUNS_MAX`` of ``RUNS_MAX_DAYS`` days) and mark the file dirty."""
        self.runs = emitter_runs.prune_runs([*self.runs, record], now_ts)
        self.dirty = True

    def load(self) -> None:
        """Load from disk; a missing, corrupt or odd file means no model. Never raises."""
        self._reset()
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError) as err:
            _LOGGER.warning("emitter_model: could not read the model file, a new fit will run: %s", err)
            return
        if not isinstance(raw, dict):
            _LOGGER.warning("emitter_model: model file has an unexpected shape, a new fit will run")
            return
        model = raw.get("model")
        self.model = model if isinstance(model, dict) else None
        self.mass_f = _opt_float(raw.get("mass_f"))
        self.emitter_f = _opt_float(raw.get("emitter_f"))
        at = raw.get("state_at")
        self.state_at = at if isinstance(at, str) else None
        last = raw.get("last_fit")
        self.last_fit = last if isinstance(last, dict) else None
        err_text = raw.get("last_fit_error")
        self.last_fit_error = err_text if isinstance(err_text, str) else None
        attempt = raw.get("fit_attempt_at")
        self.fit_attempt_at = attempt if isinstance(attempt, str) else None
        scores = raw.get("scores")
        self.scores = scores if isinstance(scores, dict) else None
        runs = raw.get("runs")
        self.runs = (
            [r for r in runs if isinstance(r, dict) and isinstance(r.get("t_stop"), int | float)][
                -emitter_runs.RUNS_MAX :
            ]
            if isinstance(runs, list)
            else []
        )
        self.overshoot = emitter_runs.overshoot_state_ok(raw.get("overshoot"))
        self.early_stop = emitter_runs.early_state_ok(raw.get("early_stop"))

    def save(self) -> bool:
        """Atomic write (tempfile + os.replace), 0o600 on non-Windows. True on success. Never raises."""
        tmp_path_str: str | None = None
        try:
            serialized = json.dumps(
                {
                    "v": _FORMAT_VERSION,
                    "model": self.model,
                    "mass_f": self.mass_f,
                    "emitter_f": self.emitter_f,
                    "state_at": self.state_at,
                    "last_fit": self.last_fit,
                    "last_fit_error": self.last_fit_error,
                    "fit_attempt_at": self.fit_attempt_at,
                    "scores": self.scores,
                    "runs": list(self.runs),
                    "overshoot": self.overshoot,
                    "early_stop": self.early_stop,
                },
                separators=(",", ":"),
                allow_nan=False,
            )
            tmp_fd, tmp_path_str = tempfile.mkstemp(
                dir=self._path.parent, prefix="climate_advisor_emitter_model_", suffix=".tmp"
            )
            with os.fdopen(tmp_fd, "w", encoding="utf-8") as f:
                f.write(serialized)
            os.replace(tmp_path_str, str(self._path))
            tmp_path_str = None
            if sys.platform != "win32":
                os.chmod(str(self._path), 0o600)
            self.dirty = False
            return True
        except (OSError, TypeError, ValueError) as err:
            _LOGGER.error("emitter_model: failed to save the model file: %s", err)
            if tmp_path_str is not None:
                with contextlib.suppress(OSError):
                    os.unlink(tmp_path_str)
            return False
