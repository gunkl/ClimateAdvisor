"""The radiator / underfloor model in shadow (Issue #1775, phases 1-2).

Occupant view: choose your heating system; for radiators / underfloor Climate Advisor learns a model of it in the
background and shows how it compares with v4 in the Debug tab. Nothing changes in control. A forced-air home (the
default, and every home from before the option) runs nothing and stores nothing, and any emitter failure is invisible
to v4 and to the house.
"""

from __future__ import annotations

import json
import logging
import os
import stat
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from custom_components.climate_advisor import api, emitter_scores, emitter_shadow, prediction_engines
from custom_components.climate_advisor.const import (
    CONF_HEATING_SYSTEM,
    DEFAULT_HEATING_SYSTEM,
    EMITTER_ARCHIVE_FILE,
    EMITTER_MODEL_FILE,
    ENTRY_SCOPED_FILES,
)
from custom_components.climate_advisor.emitter_archive import EmitterArchive, EmitterModelStore
from custom_components.climate_advisor.storage_paths import remove_entry_scoped_files, resolve_entry_scoped_path
from custom_components.climate_advisor.v4_archive import V4Archive
from tests.test_predictor_emitter import TZ, _chart_rows
from tests.test_v4_shadow_wiring import _build, _seed_cycle_inputs
from tests.v4_fake_predictor import FakePredictor, install
from tools.sim_harness._loop import run_coro


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakePredictor:
    return install(monkeypatch)


# ---------------------------------------------------------------------------
# the option: an entry from before it reads as forced air
# ---------------------------------------------------------------------------


def test_an_entry_without_the_option_is_forced_air_and_runs_nothing() -> None:
    assert DEFAULT_HEATING_SYSTEM == "forced_air"
    assert prediction_engines.is_emitter_system({}) is False
    assert prediction_engines.is_emitter_system(None) is False
    assert prediction_engines.is_emitter_system({"climate_entity": "climate.x"}) is False
    assert prediction_engines.is_emitter_system({CONF_HEATING_SYSTEM: "forced_air"}) is False
    assert prediction_engines.is_emitter_system({CONF_HEATING_SYSTEM: "heat_pump_of_the_future"}) is False


@pytest.mark.parametrize("value", ["radiators", "underfloor"])
def test_radiators_and_underfloor_run_the_shadow(value: str) -> None:
    assert prediction_engines.is_emitter_system({CONF_HEATING_SYSTEM: value}) is True


def test_underfloor_may_be_slower_than_radiators() -> None:
    slow = emitter_shadow.tau_bounds("underfloor")
    fast = emitter_shadow.tau_bounds("radiators")
    assert slow[1] > fast[1]
    assert emitter_shadow.tau_bounds(None) == fast


# ---------------------------------------------------------------------------
# the model file
# ---------------------------------------------------------------------------


def _filled(store: EmitterModelStore) -> None:
    store.model = {"schema_version": 1, "confidence": "ok"}
    store.mass_f, store.emitter_f = 66.5, 2.25
    store.state_at = "2026-01-02T03:04:05+00:00"
    store.last_fit = {"at": "2026-01-02T03:15:00+00:00", "reason": "nightly", "seconds": 1.5, "ok": True}
    store.last_fit_error = "boom"
    store.fit_attempt_at = "2026-01-02T03:15:00+00:00"
    store.scores = {"heating_days": 3}
    store.dirty = True


def test_model_file_round_trip_private_and_versioned(tmp_path: Path) -> None:
    store = EmitterModelStore(tmp_path, entry_id="zoneA")
    _filled(store)
    assert store.save() is True and store.dirty is False
    path = resolve_entry_scoped_path(tmp_path, EMITTER_MODEL_FILE, "zoneA")
    assert json.loads(path.read_text())["v"] == 1
    if sys.platform != "win32":
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert [p.name for p in tmp_path.iterdir()] == [path.name], "no temp file is left behind"
    back = EmitterModelStore(tmp_path, entry_id="zoneA")
    back.load()
    for name in ("model", "mass_f", "emitter_f", "state_at", "last_fit", "last_fit_error", "fit_attempt_at", "scores"):
        assert getattr(back, name) == getattr(store, name), name
    assert back.dirty is False


@pytest.mark.parametrize("content", [None, "", "{not json", "[1, 2]", '"text"', "null"])
def test_missing_or_corrupt_model_file_loads_empty(tmp_path: Path, content: str | None) -> None:
    path = resolve_entry_scoped_path(tmp_path, EMITTER_MODEL_FILE, "zoneA")
    if content is not None:
        path.write_text(content, encoding="utf-8")
    store = EmitterModelStore(tmp_path, entry_id="zoneA")
    _filled(store)  # a reload replaces whatever was in memory
    store.load()
    assert store.model is None and store.scores is None and store.fit_attempt_at is None
    assert store.mass_f is None and store.emitter_f is None and store.last_fit is None and store.dirty is False


def test_model_file_with_odd_field_types_and_an_unknown_key_keeps_what_is_readable(tmp_path: Path) -> None:
    path = resolve_entry_scoped_path(tmp_path, EMITTER_MODEL_FILE, "zoneA")
    path.write_text(
        json.dumps(
            {
                "v": 99,
                "future_key": {"x": 1},
                "model": {"confidence": "ok"},
                "mass_f": "warm",
                "emitter_f": True,
                "state_at": 5,
                "last_fit": ["no"],
                "last_fit_error": 7,
                "fit_attempt_at": "2026-01-02T03:15:00+00:00",
                "scores": "none",
            }
        ),
        encoding="utf-8",
    )
    store = EmitterModelStore(tmp_path, entry_id="zoneA")
    store.load()
    assert store.model == {"confidence": "ok"} and store.fit_attempt_at == "2026-01-02T03:15:00+00:00"
    assert store.mass_f is None and store.emitter_f is None and store.state_at is None
    assert store.last_fit is None and store.last_fit_error is None and store.scores is None


def test_a_save_that_cannot_write_returns_false_and_leaves_no_temp_file(tmp_path: Path) -> None:
    store = EmitterModelStore(tmp_path, entry_id="zoneA")
    store.model = {"confidence": "ok"}
    store.mass_f = float("nan")  # not valid JSON: refused, never raised
    assert store.save() is False
    assert list(tmp_path.iterdir()) == []


def test_each_zone_has_its_own_files(tmp_path: Path) -> None:
    a = EmitterModelStore(tmp_path, entry_id="zoneA")
    a.model = {"confidence": "ok"}
    a.save()
    b = EmitterModelStore(tmp_path, entry_id="zoneB")
    b.load()
    assert b.model is None


# ---------------------------------------------------------------------------
# the archive
# ---------------------------------------------------------------------------


def _curve(start: datetime, value: float, steps: int = 100) -> list[tuple[datetime, float]]:
    return [(start + timedelta(minutes=15 * (i + 1)), value) for i in range(steps)]


def test_archive_is_its_own_file_and_round_trips(tmp_path: Path) -> None:
    now = datetime(2026, 1, 10, 12, 0, tzinfo=UTC)
    arch = EmitterArchive(tmp_path, entry_id="zoneA")
    assert arch.record(now, {"_ca": _curve(now, 68.5)}, "_ca") > 0
    assert arch.save() is True
    expected = resolve_entry_scoped_path(tmp_path, EMITTER_ARCHIVE_FILE, "zoneA")
    assert expected.exists() and [p.name for p in tmp_path.iterdir()] == [expected.name]
    back = EmitterArchive(tmp_path, entry_id="zoneA")
    back.load()
    start, end = now.timestamp(), (now + timedelta(hours=6)).timestamp()
    assert back.series("_ca", "1h", start, end) == arch.series("_ca", "1h", start, end) != {}
    assert set(back.series("_ca", "1h", start, end).values()) == {68.5}


def test_a_corrupt_archive_file_loads_empty(tmp_path: Path) -> None:
    resolve_entry_scoped_path(tmp_path, EMITTER_ARCHIVE_FILE, "zoneA").write_text("{broken", encoding="utf-8")
    arch = EmitterArchive(tmp_path, entry_id="zoneA")
    arch.load()
    assert arch.series("_ca", "1h", float("-inf"), float("inf")) == {}


def test_both_files_go_with_the_zone(tmp_path: Path) -> None:
    assert EMITTER_ARCHIVE_FILE in ENTRY_SCOPED_FILES and EMITTER_MODEL_FILE in ENTRY_SCOPED_FILES
    arch = EmitterArchive(tmp_path, entry_id="zoneA")
    arch.record(
        datetime(2026, 1, 10, 12, tzinfo=UTC), {"_ca": _curve(datetime(2026, 1, 10, 12, tzinfo=UTC), 68.0)}, "_ca"
    )
    arch.save()
    store = EmitterModelStore(tmp_path, entry_id="zoneA")
    store.model = {"confidence": "ok"}
    store.save()
    keep = EmitterModelStore(tmp_path, entry_id="zoneB")
    keep.model = {"confidence": "ok"}
    keep.save()
    removed = remove_entry_scoped_files(tmp_path, "zoneA", ENTRY_SCOPED_FILES)
    assert len(removed) == 2
    assert [p.name for p in tmp_path.iterdir()] == [
        resolve_entry_scoped_path(tmp_path, EMITTER_MODEL_FILE, "zoneB").name
    ]


# ---------------------------------------------------------------------------
# scores: the promotion-criteria numbers
# ---------------------------------------------------------------------------

_NOW = datetime(2026, 1, 25, 12, 0, tzinfo=UTC)


def _scored_world(*, emitter_value: float = 68.5, v4_value: float | None = 67.0, days: int = 20):
    """Heating days of 30-minute chart rows (indoor 68, a run every 4 h) and the two engines' constant guesses."""
    rows: list[dict] = []
    start = _NOW - timedelta(days=days)
    t = start
    while t <= _NOW:
        hour = int((t - start).total_seconds() // 3600)
        rows.append(
            {"ts": t.isoformat(), "hvac": "heating" if hour % 4 < 2 else "idle", "indoor": 68.0, "outdoor": 30.0}
        )
        t += timedelta(minutes=30)
    emitter = EmitterArchive(Path("/nonexistent-never-written"), entry_id="e")
    v4 = V4Archive(Path("/nonexistent-never-written"), entry_id="v") if v4_value is not None else None
    t = start
    while t <= _NOW:
        emitter.record(t, {"_ca": _curve(t, emitter_value)}, "_ca")
        if v4 is not None and v4_value is not None:
            v4.record(t, {"_ca": _curve(t, v4_value)}, "_ca")
        t += timedelta(minutes=30)
    return rows, emitter, v4


def test_scores_carry_the_promotion_numbers_for_the_emitter_v4_and_no_change() -> None:
    rows, emitter, v4 = _scored_world()
    scores = emitter_scores.compute_scores(now=_NOW, chart_rows=rows, emitter_archive=emitter, v4_archive=v4)
    assert scores["heating_days"] >= 14 and scores["min_heating_days"] == 14
    assert set(scores["leads"]) == {"1h", "4h", "12h"}
    for lead in ("1h", "4h", "12h"):
        row = scores["leads"][lead]
        assert row["n"] > 100, lead
        assert row["emitter_mae"] == pytest.approx(0.5) and row["emitter_bias"] == pytest.approx(0.5)
        assert row["v4_mae"] == pytest.approx(1.0) and row["v4_bias"] == pytest.approx(-1.0)
        assert row["flat_mae"] == pytest.approx(0.0)
        assert row["delta"] == pytest.approx(-0.5)  # negative: the emitter model is better than v4
    for event in ("post_start", "post_stop"):
        assert scores[event]["n"] > 0
        assert scores[event]["emitter_bias"] == pytest.approx(0.5) and scores[event]["v4_bias"] == pytest.approx(-1.0)


def test_scores_without_v4_leave_its_numbers_empty() -> None:
    rows, emitter, _v4 = _scored_world(v4_value=None)
    scores = emitter_scores.compute_scores(now=_NOW, chart_rows=rows, emitter_archive=emitter, v4_archive=None)
    row = scores["leads"]["4h"]
    assert row["n"] > 100 and row["emitter_mae"] == pytest.approx(0.5)
    assert row["v4_mae"] is None and row["delta"] is None and row["v4_bias"] is None


def test_scores_with_no_history_are_empty_not_an_error() -> None:
    empty = EmitterArchive(Path("/nonexistent-never-written"), entry_id="e")
    scores = emitter_scores.compute_scores(now=_NOW, chart_rows=[], emitter_archive=empty, v4_archive=None)
    assert scores["heating_days"] == 0 and scores["leads"]["1h"]["n"] == 0
    assert scores["leads"]["1h"]["emitter_mae"] is None and scores["post_stop"]["n"] == 0
    junk = [{"ts": "garbage", "indoor": "warm"}, {"ts": None}, {"event": "x"}]
    assert emitter_scores.compute_scores(now=_NOW, chart_rows=junk, emitter_archive=empty, v4_archive=None)["leads"]


def test_display_scores_converts_errors_as_differences_and_survives_garbage() -> None:
    rows, emitter, v4 = _scored_world()
    scores = emitter_scores.compute_scores(now=_NOW, chart_rows=rows, emitter_archive=emitter, v4_archive=v4)
    shown = emitter_shadow.display_scores(scores, lambda f: f * 5.0 / 9.0)  # Fahrenheit difference to Celsius
    assert shown is not None
    assert shown["leads"]["4h"]["emitter_mae"] == pytest.approx(0.5 * 5 / 9, abs=0.01)
    assert shown["leads"]["4h"]["n"] == scores["leads"]["4h"]["n"]
    assert shown["heating_days"] == scores["heating_days"] and shown["min_heating_days"] == 14
    assert emitter_shadow.display_scores(None, float) is None
    assert emitter_shadow.display_scores("nope", float) is None  # type: ignore[arg-type]
    odd = emitter_shadow.display_scores({"leads": {"1h": "x", "4h": {"n": 2, "emitter_mae": True}}}, float)
    assert odd is not None and odd["leads"]["1h"]["emitter_mae"] is None and odd["leads"]["4h"]["emitter_mae"] is None


# ---------------------------------------------------------------------------
# fit + cycle (pure halves, through the JSON the worker process gets)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def fitted() -> dict[str, Any]:
    rows = _chart_rows(1.0, days=26)
    now = datetime.fromisoformat(rows[-1]["ts"]).astimezone(TZ)
    payload = emitter_shadow.fit_job_payload(
        chart_entries=rows,
        snapshots_fn=lambda *_a, **_k: [],
        tz=TZ,
        now=now,
        heating_system="radiators",
        train_days=30.0,
    )
    model, seconds, line = emitter_shadow.run_fit_job(json.loads(json.dumps(payload)))
    return {"model": model, "now": now, "seconds": seconds, "line": line, "rows": rows}


def test_the_fit_job_round_trips_through_json_and_learns_the_emitter(fitted: dict[str, Any]) -> None:
    model = fitted["model"]
    json.dumps(model)
    assert model["confidence"] in ("ok", "low")
    assert "tau_e=" in fitted["line"] and fitted["seconds"] >= 0
    summary = emitter_shadow.model_summary(model)
    assert summary["has_model"] is True and summary["diagnostics"]["tau_e_h"] == pytest.approx(1.0, abs=0.6)
    assert {"tau_e_h", "confidence", "cost_cut", "post_stop_rise_min"} <= set(summary["diagnostics"])


def test_summary_of_nothing_or_garbage_is_no_model() -> None:
    for bad in (None, {}, {"schema_version": 999}, "x", {"confidence": "ok"}):
        assert emitter_shadow.model_summary(bad)["has_model"] is False  # type: ignore[arg-type]


def test_the_cycle_advances_the_filters_and_predicts(fitted: dict[str, Any]) -> None:
    from custom_components.climate_advisor.predictor_v4 import V4Input

    now = fitted["now"]
    inputs = [
        V4Input(ts=now + timedelta(minutes=15 * (i + 1)), outdoor_f=40.0, heat_sp_f=68.0, cool_sp_f=None)
        for i in range(96)
    ]
    fields = {
        "outdoor_f": 40.0,
        "forecast_outdoor_f": 40.0,
        "hvac_action": "heating",
        "fan_running": False,
        "windows_open": False,
        "heat_sp_f": 68.0,
        "cool_sp_f": None,
    }
    preds, mass, emitter = emitter_shadow.run_cycle(
        model_dict=fitted["model"], now=now, tz=TZ, reading=66.0, mass_f=None, emitter_f=None, steps=4,
        sample_fields=fields, inputs=inputs,
    )  # fmt: skip
    assert preds is not None and len(next(iter(preds.values()))) > 0
    assert mass is not None and emitter is not None
    none, mass2, _em = emitter_shadow.run_cycle(
        model_dict=fitted["model"], now=now, tz=TZ, reading=66.0, mass_f=mass, emitter_f=emitter, steps=1,
        sample_fields=fields, inputs=[],
    )  # fmt: skip
    assert none is None and mass2 is not None
    with pytest.raises(ValueError):
        emitter_shadow.run_cycle(
            model_dict={"schema_version": 999}, now=now, tz=TZ, reading=66.0, mass_f=None, emitter_f=None, steps=1,
            sample_fields=fields, inputs=inputs,
        )  # fmt: skip


# ---------------------------------------------------------------------------
# the coordinator: forced air runs and stores nothing
# ---------------------------------------------------------------------------


def _emitter_files(coord) -> list[str]:
    return sorted(p.name for p in Path(coord.hass.config.config_dir).iterdir() if "emitter" in p.name)


def _cycle(coord, scheduler, *, drain: bool = False) -> None:
    """The two hooks the coordinator cycle runs, in its order: v4's, then the emitter's."""
    with scheduler.installed():
        run_coro(coord._v4_shadow_cycle())
        run_coro(coord._emitter_shadow_cycle())
        if drain:
            scheduler.advance_by(0)


def _restore_and_cycle(coord, scheduler, *, advance: bool = True) -> None:
    with scheduler.installed():
        run_coro(coord.async_restore_state())
    _seed_cycle_inputs(coord, scheduler)
    _cycle(coord, scheduler, drain=advance)


def test_forced_air_runs_nothing_and_stores_nothing(fake: FakePredictor, monkeypatch: pytest.MonkeyPatch) -> None:
    ran: list[str] = []
    monkeypatch.setattr(emitter_shadow, "run_fit", lambda **_k: ran.append("fit"))
    monkeypatch.setattr(emitter_shadow, "run_cycle", lambda **_k: ran.append("cycle"))
    coord, _hass, scheduler = _build()
    assert coord.config.get(CONF_HEATING_SYSTEM, DEFAULT_HEATING_SYSTEM) == "forced_air"
    _restore_and_cycle(coord, scheduler)
    with scheduler.installed():
        assert coord._emitter_start_fit("nightly") is False
        run_coro(coord._v4_nightly_fit())
        run_coro(coord._v4_flush_on_shutdown())
        scheduler.advance_by(0)
    assert ran == [] and coord._emitter_fit_running is False
    assert coord.emitter_model_summary() is None
    assert _emitter_files(coord) == []
    assert len(fake.fit_calls) >= 1, "v4 is untouched"


def test_an_old_entry_with_an_unknown_value_is_forced_air(fake: FakePredictor) -> None:
    coord, _hass, scheduler = _build()
    coord.config[CONF_HEATING_SYSTEM] = "steam"
    _restore_and_cycle(coord, scheduler)
    assert coord._emitter_start_fit("nightly") is False and coord.emitter_model_summary() is None
    assert _emitter_files(coord) == []


# ---------------------------------------------------------------------------
# the coordinator: radiators / underfloor learn in the background
# ---------------------------------------------------------------------------


@pytest.fixture
def stub_fit(monkeypatch: pytest.MonkeyPatch, fitted: dict[str, Any]) -> list[dict]:
    """The real fit is tested above; here the scheduling is: run_fit returns the module-scoped model."""
    calls: list[dict] = []

    def run_fit(**kw: Any):
        calls.append(kw)
        return fitted["model"], 0.2, "confidence=ok tau_e=1.0h cost_cut=0.7 anchors=160"

    monkeypatch.setattr(emitter_shadow, "run_fit", run_fit)
    return calls


@pytest.mark.parametrize("system", ["radiators", "underfloor"])
def test_nightly_fit_runs_beside_v4_and_is_stored(
    fake: FakePredictor, stub_fit: list[dict], system: str, caplog: pytest.LogCaptureFixture
) -> None:
    coord, _hass, scheduler = _build()
    coord.config[CONF_HEATING_SYSTEM] = system
    _seed_cycle_inputs(coord, scheduler)
    caplog.set_level(logging.INFO)
    with scheduler.installed():
        run_coro(coord.async_restore_state())
        run_coro(coord._v4_nightly_fit())
        scheduler.advance_by(0)
    assert len(stub_fit) == 1 and stub_fit[0]["heating_system"] == system
    assert len(fake.fit_calls) >= 1, "v4 fitted too"
    assert coord._emitter_store.model is not None and coord._emitter_store.last_fit["ok"] is True
    reloaded = EmitterModelStore(Path(coord.hass.config.config_dir), entry_id=coord._entry_id)
    reloaded.load()
    assert reloaded.model == coord._emitter_store.model and reloaded.fit_attempt_at is not None
    assert any("emitter fit (nightly)" in r.getMessage() for r in caplog.records)
    assert coord._emitter_fit_running is False


def test_a_failing_emitter_fit_is_isolated_from_v4(
    fake: FakePredictor, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def boom(**_k: Any):
        raise RuntimeError("emitter exploded")

    monkeypatch.setattr(emitter_shadow, "run_fit", boom)
    coord, _hass, scheduler = _build()
    coord.config[CONF_HEATING_SYSTEM] = "radiators"
    _seed_cycle_inputs(coord, scheduler)
    with scheduler.installed():
        run_coro(coord.async_restore_state())
        run_coro(coord._v4_nightly_fit())  # does not raise
        scheduler.advance_by(0)
    assert len(fake.fit_calls) >= 1 and coord._v4_store.v4_model is not None, "v4 fitted and stored its model"
    assert coord._emitter_store.model is None
    assert coord._emitter_store.last_fit["ok"] is False and coord._emitter_store.last_fit_error
    assert coord._emitter_fit_running is False, "a failure frees the next fit"
    assert any("emitter fit (nightly) failed" in r.getMessage() for r in caplog.records)


def test_an_emitter_start_that_raises_cannot_stop_the_v4_fit(
    fake: FakePredictor, monkeypatch: pytest.MonkeyPatch
) -> None:
    coord, _hass, scheduler = _build()
    coord.config[CONF_HEATING_SYSTEM] = "radiators"
    _seed_cycle_inputs(coord, scheduler)

    def boom(_reason: str) -> bool:
        raise RuntimeError("cannot start")

    monkeypatch.setattr(coord, "_emitter_start_fit", boom)
    with scheduler.installed():
        run_coro(coord._v4_nightly_fit())  # does not raise
        scheduler.advance_by(0)
    assert len(fake.fit_calls) >= 1


def test_an_unusable_refit_keeps_the_model_in_use(fake: FakePredictor, monkeypatch: pytest.MonkeyPatch, fitted) -> None:
    coord, _hass, scheduler = _build()
    coord.config[CONF_HEATING_SYSTEM] = "radiators"
    _seed_cycle_inputs(coord, scheduler)
    coord._emitter_store.model = fitted["model"]
    none = {**fitted["model"], "confidence": "none"}
    monkeypatch.setattr(emitter_shadow, "run_fit", lambda **_k: (none, 0.1, "confidence=none"))
    with scheduler.installed():
        assert coord._emitter_start_fit("nightly") is True
        assert coord._emitter_start_fit("nightly") is False, "one at a time"
        scheduler.advance_by(0)
    assert coord._emitter_store.model == fitted["model"] and coord._emitter_store.last_fit["unusable"] is True


def test_a_restart_within_six_hours_does_not_refit(fake: FakePredictor, stub_fit: list[dict]) -> None:
    coord, _hass, scheduler = _build()
    coord.config[CONF_HEATING_SYSTEM] = "radiators"
    stamp = (scheduler.now() - timedelta(hours=1)).isoformat()
    seed = EmitterModelStore(Path(coord.hass.config.config_dir), entry_id=coord._entry_id)
    seed.fit_attempt_at = stamp
    assert seed.save()
    _restore_and_cycle(coord, scheduler)
    assert stub_fit == [] and coord._emitter_last_fit_attempt is not None


def test_the_cycle_predicts_archives_and_persists_state(fake: FakePredictor, fitted: dict[str, Any]) -> None:
    coord, _hass, scheduler = _build()
    coord.config[CONF_HEATING_SYSTEM] = "radiators"
    coord._emitter_store.model = fitted["model"]
    _seed_cycle_inputs(coord, scheduler)
    _cycle(coord, scheduler)
    assert coord._emitter_store.mass_f is not None and coord._emitter_store.state_at is not None
    assert coord._emitter_archive.slot_count().get("_ca", 0) > 0
    with scheduler.installed():
        run_coro(coord._v4_flush_on_shutdown())
    assert len(_emitter_files(coord)) == 2
    reloaded = EmitterModelStore(Path(coord.hass.config.config_dir), entry_id=coord._entry_id)
    reloaded.load()
    assert reloaded.state_at == coord._emitter_store.state_at and reloaded.scores is not None


def test_a_failing_emitter_cycle_is_invisible_to_v4(
    fake: FakePredictor, monkeypatch: pytest.MonkeyPatch, fitted: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    def boom(**_k: Any):
        raise RuntimeError("emitter cycle exploded")

    monkeypatch.setattr(emitter_shadow, "run_cycle", boom)
    coord, _hass, scheduler = _build()
    coord.config[CONF_HEATING_SYSTEM] = "radiators"
    coord._emitter_store.model = fitted["model"]
    coord._v4_store.v4_model = {
        "schema_version": 1,
        "fitted_at": "2026-01-15T03:15:00+00:00",
        "primary": coord.config["climate_entity"],
        "sensors": [coord.config["climate_entity"]],
        "confidence": "ok",
        "fit": {"n_anchors": 50, "span_days": 14.0, "mae_by_lead": {}},
    }
    _seed_cycle_inputs(coord, scheduler)
    caplog.set_level(logging.DEBUG)
    _cycle(coord, scheduler)  # does not raise
    _cycle(coord, scheduler)
    warns = [
        r for r in caplog.records if r.levelno == logging.WARNING and "emitter shadow cycle failed" in r.getMessage()
    ]
    assert len(warns) == 1, "a repeating failure is warned once"
    assert len(fake.predict_calls) >= 2 and coord._v4_archive.data != {}, "v4 predicted and archived regardless"
    assert coord._emitter_archive.slot_count() == {}


def test_a_stored_none_model_retries_only_after_the_back_off(fake: FakePredictor, stub_fit: list[dict]) -> None:
    coord, _hass, scheduler = _build()
    coord.config[CONF_HEATING_SYSTEM] = "radiators"
    coord._emitter_store.model = {"schema_version": 1, "confidence": "none"}
    _seed_cycle_inputs(coord, scheduler)
    _cycle(coord, scheduler, drain=True)
    assert len(stub_fit) == 1, "a none model is retried like no model"
    _cycle(coord, scheduler, drain=True)
    assert len(stub_fit) == 1, "but not again within the 6 h back-off"


# ---------------------------------------------------------------------------
# the Debug payload
# ---------------------------------------------------------------------------


def test_summary_is_none_for_forced_air_and_labelled_for_the_others(fitted: dict[str, Any]) -> None:
    coord, _hass, _scheduler = _build()
    assert coord.emitter_model_summary() is None
    coord.config[CONF_HEATING_SYSTEM] = "underfloor"
    empty = coord.emitter_model_summary()
    assert empty is not None and empty["has_model"] is False
    assert empty["label"] == "Radiator / underfloor model (shadow)" and empty["heating_system"] == "underfloor"
    coord._emitter_store.model = fitted["model"]
    coord._emitter_store.scores = {
        "heating_days": 3,
        "min_heating_days": 14,
        "leads": {"1h": {"n": 5, "emitter_mae": 0.4}},
    }
    full = coord.emitter_model_summary()
    assert full is not None and full["has_model"] is True
    assert {"tau_e_h", "confidence", "cost_cut", "post_stop_rise_min"} <= set(full["diagnostics"])
    assert full["scores"]["leads"]["1h"]["emitter_mae"] is not None and full["scores"]["heating_days"] == 3
    assert full["unit"] and "fit_running" in full and "last_fit" in full


def test_a_broken_store_gives_an_error_stub_not_an_exception() -> None:
    coord, _hass, _scheduler = _build()
    coord.config[CONF_HEATING_SYSTEM] = "radiators"
    coord._emitter_store = None
    out = coord.emitter_model_summary()
    assert out is not None and out["has_model"] is False and out["error"] is True


def _engines_payload(summary: dict | None) -> dict[str, Any]:
    from tests.test_cov_api import _call, _coordinator

    coord = _coordinator(config={})
    coord.learning.get_engine_status.return_value = {"engines": []}
    coord.emitter_model_summary.return_value = summary
    response, _ = _call(api.ClimateAdvisorEnginesView, coord)
    assert response.status == 200
    return response.json_data


def test_the_engines_payload_carries_the_emitter_beside_v4_only_when_there_is_one() -> None:
    summary = {"label": "Radiator / underfloor model (shadow)", "has_model": True}
    with_emitter = _engines_payload(summary)
    assert with_emitter["emitter"] == summary and "v4" in with_emitter
    assert "emitter" not in _engines_payload(None), "a forced-air zone has no emitter section"


# ---------------------------------------------------------------------------
# degraded inputs: the fit and the display never raise on what a real install can hand them
# ---------------------------------------------------------------------------


def test_the_fit_survives_a_broken_forecast_archive_and_a_missing_one(fitted: dict[str, Any]) -> None:
    def broken(*_a: Any, **_k: Any):
        raise OSError("forecast archive unreadable")

    for snapshots_fn in (broken, None):
        model, _seconds, _line = emitter_shadow.run_fit(
            chart_entries=fitted["rows"], snapshots_fn=snapshots_fn, tz=TZ, now=fitted["now"],
            heating_system="underfloor", train_days=30.0,
        )  # fmt: skip
        assert model["confidence"] in ("ok", "low", "none")


def test_the_fit_without_a_training_window_reads_every_row(fitted: dict[str, Any]) -> None:
    payload = emitter_shadow.fit_job_payload(
        chart_entries=fitted["rows"], snapshots_fn=lambda *_a, **_k: [], tz=TZ, now=fitted["now"],
        heating_system="radiators",
    )  # fmt: skip
    assert payload["train_days"] is None and len(payload["chart_entries"]) == len(fitted["rows"])
    model, _s, _l = emitter_shadow.run_fit_job(json.loads(json.dumps(payload)))
    assert model["confidence"] in ("ok", "low", "none")


def test_a_summary_that_cannot_be_built_reads_as_no_model(
    monkeypatch: pytest.MonkeyPatch, fitted: dict[str, Any]
) -> None:
    from custom_components.climate_advisor import predictor_emitter

    def boom(_model: Any):
        raise RuntimeError("diagnostics broke")

    monkeypatch.setattr(predictor_emitter, "emitter_diagnostics", boom)
    assert emitter_shadow.model_summary(fitted["model"])["has_model"] is False


def test_scores_that_cannot_be_converted_read_as_none() -> None:
    def boom(_f: float) -> float:
        raise ValueError("unit conversion broke")

    assert emitter_shadow.display_scores({"leads": {"1h": {"n": 1, "emitter_mae": 0.4}}}, boom) is None


def test_a_failed_model_save_cleans_up_its_temp_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = EmitterModelStore(tmp_path, entry_id="zoneA")
    store.model = {"confidence": "ok"}

    def refuse(*_a: Any, **_k: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", refuse)
    assert store.save() is False
    assert list(tmp_path.iterdir()) == []


# ---------------------------------------------------------------------------
# coordinator edges: shutdown, bad stamps, a missing chart row, a failing scorer or flush
# ---------------------------------------------------------------------------


def _radiators(fitted: dict[str, Any] | None = None):
    coord, _hass, scheduler = _build()
    coord.config[CONF_HEATING_SYSTEM] = "radiators"
    if fitted is not None:
        coord._emitter_store.model = fitted["model"]
    return coord, scheduler


@pytest.mark.parametrize("flag", ["_shut_down", "_ha_stopping"])
def test_no_fit_starts_once_the_zone_or_home_assistant_is_stopping(fake: FakePredictor, flag: str) -> None:
    coord, _scheduler = _radiators()
    setattr(coord, flag, True)
    assert coord._emitter_start_fit("nightly") is False and coord._emitter_fit_running is False


def test_a_fit_that_cannot_be_scheduled_frees_the_next_one(
    fake: FakePredictor, monkeypatch: pytest.MonkeyPatch
) -> None:
    coord, _scheduler = _radiators()

    def boom(*_a: Any, **_k: Any):
        raise RuntimeError("no task")

    monkeypatch.setattr(coord, "_spawn", boom)
    with pytest.raises(RuntimeError):
        coord._emitter_start_fit("nightly")
    assert coord._emitter_fit_running is False


@pytest.mark.parametrize("stamp", ["not a date", "2026-01-02T03:15:00", 12345, None])
def test_an_unreadable_attempt_stamp_does_not_throttle(fake: FakePredictor, stamp: Any) -> None:
    coord, _scheduler = _radiators()
    coord._emitter_store.fit_attempt_at = stamp
    coord._emitter_restore_attempt_throttle()  # a naive stamp raises TypeError inside; ignored
    assert coord._emitter_last_fit_attempt is None


def test_unload_while_fitting_drops_the_result(
    fake: FakePredictor, monkeypatch: pytest.MonkeyPatch, fitted: dict[str, Any]
) -> None:
    coord, scheduler = _radiators()

    def run_fit(**_k: Any):
        coord._shut_down = True  # the zone unloads while the worker runs
        return fitted["model"], 0.1, "confidence=ok"

    monkeypatch.setattr(emitter_shadow, "run_fit", run_fit)
    with scheduler.installed():
        assert coord._emitter_start_fit("nightly") is True
        scheduler.advance_by(0)
    assert coord._emitter_store.model is None and coord._emitter_fit_running is False


def test_the_cycle_does_nothing_after_unload_and_without_this_cycles_row(
    fake: FakePredictor, fitted: dict[str, Any]
) -> None:
    coord, scheduler = _radiators(fitted)
    coord._hourly_forecast_temps = []
    coord._chart_log.append(
        hvac="idle", fan=False, indoor=70.0, outdoor=41.0, ts=(scheduler.now() - timedelta(hours=1)).isoformat()
    )
    _cycle(coord, scheduler)  # a stale row
    assert coord._emitter_store.state_at is None
    _seed_cycle_inputs(coord, scheduler)
    coord._shut_down = True
    _cycle(coord, scheduler)
    assert coord._emitter_store.state_at is None


def test_a_partially_built_coordinator_runs_nothing(fake: FakePredictor) -> None:
    coord, scheduler = _radiators()
    coord._emitter_store = None
    _cycle(coord, scheduler)
    assert coord._emitter_start_fit("nightly") is False


def test_a_gap_between_cycles_steps_the_filters_and_a_long_one_reseeds(
    fake: FakePredictor, fitted: dict[str, Any]
) -> None:
    coord, scheduler = _radiators(fitted)
    _seed_cycle_inputs(coord, scheduler)
    _cycle(coord, scheduler)
    first = coord._emitter_store.state_at
    assert first is not None
    scheduler._clock = scheduler._clock + timedelta(minutes=45)
    _seed_cycle_inputs(coord, scheduler)
    _cycle(coord, scheduler)
    assert coord._emitter_store.state_at != first and coord._emitter_store.mass_f is not None
    scheduler._clock = scheduler._clock + timedelta(days=3)  # longer than the filters can bridge: re-seeded
    _seed_cycle_inputs(coord, scheduler)
    _cycle(coord, scheduler)
    assert coord._emitter_store.mass_f is not None


def test_a_scorer_that_fails_keeps_the_previous_scores(
    fake: FakePredictor, monkeypatch: pytest.MonkeyPatch, fitted: dict[str, Any]
) -> None:
    def boom(**_k: Any):
        raise RuntimeError("scoring broke")

    monkeypatch.setattr(emitter_scores, "compute_scores", boom)
    coord, scheduler = _radiators(fitted)
    coord._emitter_store.scores = {"heating_days": 3}
    _seed_cycle_inputs(coord, scheduler)
    _cycle(coord, scheduler)  # does not raise; the cycle still advanced the state
    assert coord._emitter_store.scores == {"heating_days": 3} and coord._emitter_store.state_at is not None


def test_a_flush_that_fails_is_warned_and_never_raised(
    fake: FakePredictor, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    coord, scheduler = _radiators()
    coord._emitter_store.model = {"confidence": "ok"}
    coord._emitter_store.dirty = True

    def boom(*_a: Any, **_k: Any):
        raise RuntimeError("executor closed")

    monkeypatch.setattr(coord, "_executor_job", boom)
    with scheduler.installed():
        run_coro(coord._emitter_flush_on_shutdown())
    assert any("emitter shadow: could not flush on shutdown" in r.getMessage() for r in caplog.records)


# ---------------------------------------------------------------------------
# scoring rules (non-UTC zone, shoulder days, a gap in v4's archive)
# ---------------------------------------------------------------------------

_LA_NOW = datetime(2026, 1, 25, 12, 0, tzinfo=TZ)
_LA_START = _LA_NOW - timedelta(days=20)  # 12:00 local; the 4-hour heating cycle runs from here


def _phase_bias(ts: datetime) -> float:
    """+1 F in the two hours after a heating start (0 < phase <= 2 h), -1 F in the two hours after it stops."""
    phase = ((ts - _LA_START).total_seconds() / 3600.0) % 4.0
    return 1.0 if 0.0 < phase <= 2.0 else -1.0


def _la_world(*, shoulder: frozenset = frozenset(), gap=None, shoulder_extra: float = 3.0, gap_extra: float = 2.0):
    """20 days of 30-minute rows in America/Los_Angeles: indoor 68, a 2-hour heating run every 4 hours (none on the
    ``shoulder`` dates). The emitter's forecast is wrong by +/-1 F by phase (+``shoulder_extra`` on a shoulder day,
    +``gap_extra`` on the ``gap`` date); v4 says 66.5 (1.5 F cold) except on ``gap``, where it has no forecasts."""
    rows: list[dict] = []
    t = _LA_START
    while t <= _LA_NOW:
        hour = int((t - _LA_START).total_seconds() // 3600)
        heating = hour % 4 < 2 and t.date() not in shoulder
        rows.append({"ts": t.isoformat(), "hvac": "heating" if heating else "idle", "indoor": 68.0, "outdoor": 30.0})
        t += timedelta(minutes=30)
    emitter = EmitterArchive(Path("/nonexistent-never-written"), entry_id="e")
    v4 = V4Archive(Path("/nonexistent-never-written"), entry_id="v")
    t = _LA_START
    while t <= _LA_NOW:
        extra = shoulder_extra if t.date() in shoulder else gap_extra if t.date() == gap else 0.0
        curve = [
            (t + timedelta(minutes=15 * (i + 1)), 68.0 + _phase_bias(t + timedelta(minutes=15 * (i + 1))) + extra)
            for i in range(100)
        ]
        emitter.record(t, {"_ca": curve}, "_ca")
        if t.date() != gap:
            v4.record(t, {"_ca": _curve(t, 66.5)}, "_ca")
        t += timedelta(minutes=30)
    return rows, emitter, v4


_SHOULDER = frozenset(_LA_START.date() + timedelta(days=d) for d in (5, 6, 7))
_GAP = (_LA_START + timedelta(days=12)).date()


def _score(rows, emitter, v4):
    return emitter_scores.compute_scores(now=_LA_NOW, chart_rows=rows, emitter_archive=emitter, v4_archive=v4)


def test_shoulder_days_are_not_scored() -> None:
    rows, emitter, v4 = _la_world(shoulder=_SHOULDER)
    one = _score(rows, emitter, v4)["leads"]["1h"]
    # the emitter is +/-1 F on heating days and 2-4 F off on shoulder days: only the heating days are scored
    assert one["emitter_mae"] == pytest.approx(1.0) and one["v4_mae"] == pytest.approx(1.5)
    assert one["delta"] == pytest.approx(-0.5)


def test_a_point_v4_has_no_forecast_for_is_dropped_for_the_emitter_too() -> None:
    rows, emitter, v4 = _la_world(gap=_GAP)
    scores = _score(rows, emitter, v4)
    one = scores["leads"]["1h"]
    # on the gap day the emitter is 2 F worse; the rule scores both models on the same points only
    assert one["emitter_mae"] == pytest.approx(1.0) and one["v4_mae"] == pytest.approx(1.5)
    full_rows, full_emitter, full_v4 = _la_world()
    assert one["n"] < _score(full_rows, full_emitter, full_v4)["leads"]["1h"]["n"]


def test_post_start_and_post_stop_bias_are_not_swapped() -> None:
    rows, emitter, v4 = _la_world()
    scores = _score(rows, emitter, v4)
    assert scores["post_start"]["n"] > 50 and scores["post_stop"]["n"] > 50
    assert scores["post_start"]["emitter_bias"] == pytest.approx(1.0)
    assert scores["post_stop"]["emitter_bias"] == pytest.approx(-1.0)
    assert scores["post_start"]["v4_bias"] == pytest.approx(-1.5) == scores["post_stop"]["v4_bias"]


def test_heating_days_count_only_days_the_model_was_scored_on() -> None:
    """29 days of heating in the chart log but only 14 hours of emitter forecasts: not "30 of 14 needed"."""
    now = datetime(2026, 1, 30, 12, 0, tzinfo=TZ)
    rows = []
    t = now - timedelta(days=29)
    while t <= now:
        rows.append(
            {"ts": t.isoformat(), "hvac": "heating" if t.hour % 4 < 2 else "idle", "indoor": 68.0, "outdoor": 30.0}
        )
        t += timedelta(minutes=30)
    emitter = EmitterArchive(Path("/nonexistent-never-written"), entry_id="e")
    t = now - timedelta(hours=14)
    while t <= now:
        emitter.record(t, {"_ca": _curve(t, 68.5)}, "_ca")
        t += timedelta(minutes=30)
    scores = emitter_scores.compute_scores(now=now, chart_rows=rows, emitter_archive=emitter, v4_archive=None)
    assert scores["heating_days"] <= 2 < scores["min_heating_days"], scores["heating_days"]
    assert scores["leads"]["1h"]["heating_days"] <= 2 and scores["leads"]["12h"]["heating_days"] <= 2


def test_heating_days_skip_the_shoulder_and_the_days_v4_has_no_forecast_for() -> None:
    rows, emitter, v4 = _la_world(shoulder=_SHOULDER, gap=_GAP)
    scores = _score(rows, emitter, v4)
    every_day = {datetime.fromisoformat(r["ts"]).date() for r in rows}
    # today is not scored yet at the 12 h lead (its forecasts are for later than now)
    expected = every_day - _SHOULDER - {_GAP, _LA_NOW.date()}
    assert scores["heating_days"] == len(expected) == scores["leads"]["12h"]["heating_days"]


def test_the_summary_converts_errors_to_the_users_unit() -> None:
    coord, _hass, _scheduler = _build()
    coord.config[CONF_HEATING_SYSTEM] = "radiators"
    coord.config["temp_unit"] = "celsius"
    coord._emitter_store.scores = {
        "heating_days": 3,
        "min_heating_days": 14,
        "leads": {
            "1h": {"n": 5, "emitter_mae": 1.8, "v4_mae": 3.6, "delta": -1.8, "emitter_bias": -0.9, "v4_bias": 0.0}
        },
    }
    one = coord.emitter_model_summary()["scores"]["leads"]["1h"]  # type: ignore[index]
    assert one["emitter_mae"] == pytest.approx(1.0) and one["v4_mae"] == pytest.approx(
        2.0
    )  # 1.8 F is 1.0 C: a difference
    assert one["delta"] == pytest.approx(-1.0) and one["emitter_bias"] == pytest.approx(-0.5)
    assert coord.emitter_model_summary()["unit"] == "°C"  # type: ignore[index]


# ---------------------------------------------------------------------------
# fit order: the emitter never goes ahead of this zone's v4 work
# ---------------------------------------------------------------------------


def test_the_emitter_fit_starts_only_after_v4_has_finished(
    fake: FakePredictor, stub_fit: list[dict], monkeypatch: pytest.MonkeyPatch
) -> None:
    coord, _hass, scheduler = _build()
    coord.config[CONF_HEATING_SYSTEM] = "radiators"
    _seed_cycle_inputs(coord, scheduler)
    seen: dict[str, Any] = {}
    real_fit = fake.fit

    def spy(*a: Any, **kw: Any):
        seen["emitter_started_during_v4"] = coord._emitter_fit_running or coord._emitter_fit_task is not None
        seen["v4_running"] = coord._v4_fit_running
        seen["emitter_fits_before_v4"] = len(stub_fit)
        return real_fit(*a, **kw)

    monkeypatch.setattr(fake, "fit", spy)
    with scheduler.installed():
        run_coro(coord.async_restore_state())
        run_coro(coord._v4_nightly_fit())
        assert coord._emitter_fit_pending == "nightly", "remembered, not started"
        scheduler.advance_by(0)
    assert seen == {"emitter_started_during_v4": False, "v4_running": True, "emitter_fits_before_v4": 0}
    assert len(stub_fit) == 1, "and it ran once v4 was done"
    assert coord._emitter_fit_pending is None and coord._emitter_store.model is not None


def test_first_and_retry_fits_wait_for_v4_too(fake: FakePredictor, stub_fit: list[dict]) -> None:
    coord, _hass, scheduler = _build()
    coord.config[CONF_HEATING_SYSTEM] = "radiators"
    _seed_cycle_inputs(coord, scheduler)
    with scheduler.installed():
        run_coro(coord._v4_shadow_cycle())  # starts v4's first fit
        assert coord._v4_fit_running is True
        run_coro(coord._emitter_shadow_cycle())  # the emitter's first fit is due, but v4's is running
        assert coord._emitter_fit_running is False and coord._emitter_fit_pending == "first"
        scheduler.advance_by(0)
    assert len(fake.fit_calls) == 1 and len(stub_fit) == 1


def test_a_replay_in_flight_also_holds_the_emitter_fit_back(fake: FakePredictor, stub_fit: list[dict]) -> None:
    coord, _hass, scheduler = _build()
    coord.config[CONF_HEATING_SYSTEM] = "radiators"
    coord._v4_night_replay_running = True
    assert coord._emitter_start_fit("nightly") is False and coord._emitter_fit_pending == "nightly"
    coord._v4_night_replay_running = False
    with scheduler.installed():
        coord._emitter_run_pending()
        scheduler.advance_by(0)
    assert len(stub_fit) == 1


# ---------------------------------------------------------------------------
# a refit that lands during a cycle: the filter states of the old model are dropped
# ---------------------------------------------------------------------------


def test_filter_states_of_a_replaced_model_are_not_stored(
    fake: FakePredictor, monkeypatch: pytest.MonkeyPatch, fitted: dict[str, Any]
) -> None:
    coord, scheduler = _radiators(fitted)
    _seed_cycle_inputs(coord, scheduler)
    real = emitter_shadow.run_cycle

    def refit_meanwhile(**kw: Any):
        coord._emitter_store.model = {**fitted["model"], "fitted_at": "2026-02-01T03:15:00+00:00"}  # a new model object
        return real(**kw)

    monkeypatch.setattr(emitter_shadow, "run_cycle", refit_meanwhile)
    _cycle(coord, scheduler)
    assert coord._emitter_store.mass_f is None and coord._emitter_store.state_at is None
