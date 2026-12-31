"""One replacement for the same name in several modules (the coordinator and the zone parts import their own)."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock, patch


class MultiPatch:
    """``patch`` for ``<module>.<name>`` in every module of the package given, started and stopped together."""

    def __init__(self, modules: tuple[str, ...], name: str, new: Any) -> None:
        self._new = new
        self._patches = [patch(f"custom_components.climate_advisor.{m}.{name}", new) for m in modules]

    def start(self) -> None:
        for p in self._patches:
            p.start()

    def stop(self) -> None:
        for p in reversed(self._patches):
            p.stop()

    def __enter__(self) -> Any:
        self.start()
        return self._new

    def __exit__(self, *_exc: object) -> None:
        self.stop()


def patch_run_clock() -> MultiPatch:
    """``dt_util`` replaced by one mock in the coordinator, in the part that times the runs, in the predictions and in
    the part that judges changes at the thermostat."""
    return MultiPatch(
        ("coordinator", "day_record_live", "predictions_live", "manual_changes_live"), "dt_util", MagicMock()
    )


def patch_zone_clock(new: Any) -> MultiPatch:
    """``dt_util`` replaced in the coordinator, in the parts that learn from readings and in the predictions."""
    return MultiPatch(
        (
            "coordinator",
            "day_record_live",
            "manual_changes_live",
            "history_fits",
            "history_fits_live",
            "observations_live",
            "chart_live",
            "chart_data",
            "indoor_prediction",
            "outdoor_air_live",
            "outdoor_curve",
            "predictions_live",
            "target_band",
        ),
        "dt_util",
        new,
    )
