"""Pre-1.0 cleanup: the two house-model engines share one base, engine ids are not branched on, one JS name helper.

The behaviour of each engine is pinned by ``test_prediction_engines*.py`` and ``test_emitter_engine_1775.py``
(unchanged); this file pins the shape: the shared interface, the unchanged ids / labels / files, that the registry
reads engine attributes rather than ids (a fake engine with a new id drives the same paths), the JS helper, and the
one restart-throttle helper both engines' fits use."""

from __future__ import annotations

import re
import shutil
import subprocess
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from custom_components.climate_advisor import prediction_engines as pe
from custom_components.climate_advisor.time_utils import restored_attempt_age
from tests.test_emitter_phase4a_1775 import _emitter_source, _v4_source

ROOT = Path(__file__).resolve().parent.parent
FRONTEND = ROOT / "custom_components" / "climate_advisor" / "frontend"

_INTERFACE = (
    "id",
    "label",
    "state_file",
    "archive_file",
    "fit",
    "predict",
    "confidence",
    "state_of",
    "future_path",
    "past",
    "control_model",
    "control_path",
    "loader",
    "fit_running_attr",
    "store_attr",
    "model_attr",
    "future_attr",
    "control_future_attr",
    "archive_attr",
    "emitter_aware",
)


def test_both_house_engines_share_the_base_and_its_interface() -> None:
    v4, em = pe.ENGINES["v4"], pe.ENGINES["emitter"]
    assert isinstance(v4, pe._HouseModelEngine) and isinstance(em, pe._HouseModelEngine)
    assert not isinstance(pe.ENGINES["v3"], pe._HouseModelEngine)
    for name in _INTERFACE:
        assert hasattr(v4, name) and hasattr(em, name), name
    for fn in ("fit", "predict", "confidence", "state_of", "future_path", "control_model", "control_path", "past"):
        # one implementation, not a copy per engine
        assert getattr(type(v4), fn) is getattr(type(em), fn) is getattr(pe._HouseModelEngine, fn), fn
    assert pe.control_capable(v4) and pe.control_capable(em)
    assert pe.is_available(v4, {}) and not pe.is_available(em, {})  # only the emitter model has an availability rule


def test_ids_labels_and_files_are_unchanged() -> None:
    rows = {e.id: (e.label, e.state_file, e.archive_file) for e in pe.ENGINES.values()}
    assert rows == {
        "v3": ("v3", "climate_advisor_learning.json", "climate_advisor_learning.json"),
        "v4": ("Standard model (v4)", pe.V4Engine.state_file, pe.V4Engine.archive_file),
        "emitter": ("Radiator / underfloor model", pe.EmitterEngine.state_file, pe.EmitterEngine.archive_file),
    }
    assert (pe.V4Engine.state_file, pe.V4Engine.archive_file) == (
        "climate_advisor_v4_model.json",
        "climate_advisor_v4_archive.json",
    )
    assert [(e.fit_running_attr, e.store_attr, e.model_attr) for e in (pe.V4Engine(), pe.EmitterEngine())] == [
        ("v4.fit_running", "v4.store", "v4_model"),
        ("emitter.fit_running", "emitter.store", "model"),
    ]
    assert (pe.V4Engine.emitter_aware, pe.EmitterEngine.emitter_aware) == (False, True)


class _FakeV5(pe.V4Engine):
    """A new engine on v4's pieces under its own id, store and flags: nothing in the registry may name ``v4`` for it."""

    id = "v5"
    label = "v5 test"
    fit_running_attr = "_v5_fit_running"
    store_attr = "_v5_store"
    future_attr = "_v5_last_future"
    control_future_attr = "_v5_control_future"
    archive_attr = "_v5_archive"


@pytest.fixture
def fake_v5() -> Iterator[_FakeV5]:
    engine = _FakeV5()
    pe.register(engine)
    yield engine
    pe.unregister("v5")


def test_the_registry_reads_engine_attributes_not_ids(fake_v5: _FakeV5) -> None:
    cfg = {"primary_engine": "v5"}
    model = _v4_source().v4.store.v4_model
    ready = SimpleNamespace(_v5_store=SimpleNamespace(v4_model=model), _v5_fit_running=False)
    stepper = pe.control_stepper(ready, cfg)
    assert stepper is not None and stepper.step_heat is None  # a house stepper for an id the module never named
    reference = pe.control_stepper(_v4_source(), {"primary_engine": "v4"})
    assert reference is not None
    assert (stepper.heat_gain, stepper.cool_gain) == (reference.heat_gain, reference.cool_gain)
    ref_src = _v4_source()
    assert pe.control_model(ready, cfg, {"k_passive": 9.9}) == pe.control_model(
        ref_src, {"primary_engine": "v4"}, {"k_passive": 9.9}
    )
    assert pe.control_model(ready, cfg, {"k_passive": 9.9})["k_active_heat"] is not None
    learning = SimpleNamespace(_v5_store=SimpleNamespace(v4_model=None), _v5_fit_running=True)
    state = pe.engine_state(learning, cfg)
    assert state["fitting"] is True and state["text"].startswith("Learning: v5 test is fitting")
    assert pe.engine_state(SimpleNamespace(_v5_fit_running=False), cfg)["fitting"] is False
    # the v4 flag does not leak into another engine's "fitting"
    assert (
        pe.engine_state(SimpleNamespace(v4=SimpleNamespace(fit_running=True), _v5_fit_running=False), cfg)["fitting"]
        is False
    )


def test_a_fitting_flag_is_per_engine_and_v3_never_fits() -> None:
    em_cfg = {"primary_engine": "emitter", "heating_system": "radiators"}
    src = SimpleNamespace(emitter=SimpleNamespace(fit_running=True), v4=SimpleNamespace(fit_running=False))
    assert pe.engine_state(src, em_cfg)["fitting"] is True
    assert pe.engine_state(src, {"primary_engine": "v4"})["fitting"] is False
    assert (
        pe.engine_state(SimpleNamespace(v4=SimpleNamespace(fit_running=True)), {"primary_engine": "v3"})["fitting"]
        is False
    )


def test_only_a_house_model_engine_gets_a_stepper() -> None:
    assert (
        pe.control_stepper(_emitter_source(), {"primary_engine": "emitter", "heating_system": "radiators"}) is not None
    )
    assert (
        pe.control_stepper(
            SimpleNamespace(predictions=SimpleNamespace(thermal_model={"confidence": "high"})), {"primary_engine": "v3"}
        )
        is None
    )


def test_the_unusable_fit_notes_are_v4s_only() -> None:
    assert hasattr(pe.V4Engine, "unusable_fit_notes") and not hasattr(pe.EmitterEngine, "unusable_fit_notes")
    src = SimpleNamespace(v4=SimpleNamespace(store=SimpleNamespace(unusable_fit=None)))
    assert pe.V4Engine().unusable_fit_notes(src) == ("", "")


# ---------------------------------------------------------------------------------------------- restart throttle
NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)


def test_restored_attempt_age() -> None:
    def age(raw: Any) -> float | None:
        return restored_attempt_age(raw, now=NOW, within_s=6 * 3600)

    assert age((NOW - timedelta(minutes=90)).isoformat()) == 5400.0
    assert age(NOW.isoformat()) == 0.0
    assert age((NOW - timedelta(hours=6)).isoformat()) is None  # the window is exclusive
    assert age((NOW + timedelta(seconds=1)).isoformat()) is None  # future-dated
    assert age("2026-12-03T10:00:00") is None  # naive next to an aware now
    assert age("not a time") is None
    assert age(None) is None and age(12345) is None


# ---------------------------------------------------------------------------------------------- JS helper
@pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")
def test_the_engine_name_helper_checks_pass() -> None:
    r = subprocess.run(
        ["node", str(ROOT / "tests" / "engine_name_f6.mjs")], capture_output=True, text=True, timeout=120
    )  # noqa: S603, S607
    assert r.returncode == 0, r.stderr + r.stdout


@pytest.mark.parametrize("page", ["chart_v2.js", "nd_analysis.js", "pa_view.js", "nd_debug.js"])
def test_no_page_keeps_its_own_engine_label_map(page: str) -> None:
    src = (FRONTEND / page).read_text(encoding="utf-8")
    assert not re.search(r"===\s*'v4'\s*\?\s*[\w.]*[Tt]\(", src), f"{page}: an id -> name ternary came back"
    assert not re.search(r"===\s*'emitter'\s*\?\s*[A-Z_]*[Tt]\(", src), f"{page}: an id -> name ternary came back"
    assert "engineName" in src
