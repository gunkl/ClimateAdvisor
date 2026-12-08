"""The per-source learning store of a two-thermostat zone (Issue #1546, part 2).

One entry-scoped file, ``climate_advisor_sources_<entry_id>.json``, written only for a zone with a second thermostat
and deleted with the zone (``const.ENTRY_SCOPED_FILES``)::

    {"v": 1,
     "runs": {"runs": {"main": [[start, end, "heat"], ...], "second": [...]}, "since": epoch, "seen": epoch},
     "second": {"climate_entity": "climate.split", "v4": <v4 model dict> | null, "emitter": <model dict> | null},
     "both": {"heat": {"runs": 3, "hours": 4.5, "rate": 2.1}, "cool": {...}},
     "last_fit": {"at", "reason", "seconds", "ok", "kind"} | null, "last_fit_error": str | null,
     "fit_attempt_at": iso | null}

The main source's models stay in the zone's existing files (v4 model, radiator / underfloor model, learning database,
cycles), unchanged, so an older release still reads them and simply ignores this file. The second source's models are
kept here under its thermostat (``second.climate_entity``): a model learned for another thermostat is never carried
forward (the v4 "same HVAC" rule, applied per source), so a different second thermostat starts learning afresh.

Every key is read with ``.get``; a missing, corrupt or odd file means "nothing learned yet". Persistence contract as
``EmitterModelStore``: blocking ``load`` / ``save`` (callers use the executor), atomic tempfile + ``os.replace``, 0o600
on non-Windows, and neither method raises.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

from .const import SOURCE_LEARNING_FILE
from .source_learning import MODES, SOURCE_SECOND, BothStats, SourceRuns
from .storage_paths import resolve_entry_scoped_path

_LOGGER = logging.getLogger(__name__)
_FORMAT_VERSION = 1
#: The second source's model kinds kept here.
MODEL_KINDS: tuple[str, str] = ("v4", "emitter")


class SourceLearningStore:
    """The second source's models, the run history of both sources and the measured combined effect."""

    def __init__(self, config_dir: Path, entry_id: str = "") -> None:
        self._path = resolve_entry_scoped_path(config_dir, SOURCE_LEARNING_FILE, entry_id)
        self.runs = SourceRuns()
        self.second_entity: str | None = None
        self.models: dict[str, dict[str, Any] | None] = dict.fromkeys(MODEL_KINDS)
        self.both: dict[str, BothStats] = {m: BothStats() for m in MODES}
        self.last_fit: dict[str, Any] | None = None
        self.last_fit_error: str | None = None
        self.fit_attempt_at: str | None = None
        self.dirty = False

    @property
    def path(self) -> Path:
        return self._path

    def adopt_second(self, entity: str, now_ts: float) -> bool:
        """Keep the models only while they were learned for ``entity``; True when they were dropped. Another thermostat
        is the second source now: its gains, after-heat, grades and runs are not evidence about this one, so it starts
        afresh from ``now_ts`` (rows before it are not attributed to it)."""
        if self.second_entity == entity:
            return False
        dropped = self.second_entity is not None and any(self.models.values())
        if self.second_entity is not None:
            self.runs.restart(SOURCE_SECOND, now_ts)
        self.second_entity = entity
        self.models = dict.fromkeys(MODEL_KINDS)
        self.both = {m: BothStats() for m in MODES}
        self.dirty = True
        return dropped

    def load(self) -> None:
        """Load from disk; a missing, corrupt or odd file means nothing learned yet. Never raises."""
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError) as err:
            _LOGGER.warning("source learning: could not read the file, the second source learns afresh: %s", err)
            return
        if not isinstance(raw, dict):
            _LOGGER.warning("source learning: the file has an unexpected shape, the second source learns afresh")
            return
        self.runs = SourceRuns.from_dict(raw.get("runs"))
        second = raw.get("second")
        if isinstance(second, dict):
            entity = second.get("climate_entity")
            self.second_entity = entity if isinstance(entity, str) and entity else None
            for kind in MODEL_KINDS:
                model = second.get(kind)
                self.models[kind] = model if isinstance(model, dict) else None
        both = raw.get("both")
        if isinstance(both, dict):
            self.both = {m: BothStats.from_dict(both.get(m)) for m in MODES}
        last = raw.get("last_fit")
        self.last_fit = last if isinstance(last, dict) else None
        err_text = raw.get("last_fit_error")
        self.last_fit_error = err_text if isinstance(err_text, str) else None
        attempt = raw.get("fit_attempt_at")
        self.fit_attempt_at = attempt if isinstance(attempt, str) else None

    def to_dict(self) -> dict[str, Any]:
        """The stored form."""
        return {
            "v": _FORMAT_VERSION,
            "runs": self.runs.to_dict(),
            "second": {"climate_entity": self.second_entity, **{k: self.models.get(k) for k in MODEL_KINDS}},
            "both": {m: self.both[m].to_dict() for m in MODES},
            "last_fit": self.last_fit,
            "last_fit_error": self.last_fit_error,
            "fit_attempt_at": self.fit_attempt_at,
        }

    def snapshot(self) -> dict[str, Any]:
        """The stored form as an independent copy, taken on the event loop (``write`` then serializes it in the
        executor while the loop keeps recording runs: ``to_dict`` copies every run, and the models are replaced, never
        changed in place). Marks the store clean; a failed ``write`` marks it dirty again."""
        data = self.to_dict()
        self.dirty = False
        return data

    def save(self) -> bool:
        """``write(snapshot())`` in one go (tests and tools; the coordinator snapshots on the loop first)."""
        return self.write(self.snapshot())

    def write(self, data: dict[str, Any]) -> bool:
        """Atomic write of ``data`` (tempfile + os.replace), 0o600 on non-Windows. True on success. Never raises."""
        tmp_path_str: str | None = None
        try:
            serialized = json.dumps(data, separators=(",", ":"), allow_nan=False)
            tmp_fd, tmp_path_str = tempfile.mkstemp(
                dir=self._path.parent, prefix="climate_advisor_sources_", suffix=".tmp"
            )
            with os.fdopen(tmp_fd, "w", encoding="utf-8") as f:
                f.write(serialized)
            os.replace(tmp_path_str, str(self._path))
            tmp_path_str = None
            if sys.platform != "win32":
                os.chmod(str(self._path), 0o600)
            return True
        except (OSError, TypeError, ValueError) as err:
            _LOGGER.error("source learning: failed to save the file: %s", err)
            if tmp_path_str is not None:
                with contextlib.suppress(OSError):
                    os.unlink(tmp_path_str)
            self.dirty = True
            return False
