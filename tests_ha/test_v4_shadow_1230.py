"""v4 in shadow on real Home Assistant (Issue #1230 R1): clean unload mid-fit, entry-owned task, endpoint auth.

Occupant view: saving Climate Advisor settings reloads the zone. The v4 shadow adds a nightly 03:15 timer and a fit that
can run for up to a minute in the executor; neither may outlive the old zone instance (no lingering timer, task or
thread: HA's autouse ``verify_cleanup`` fails the test otherwise), and a fit finishing after the unload must not store
a model into the dead instance. The prediction-accuracy page is behind HA's login like every other view.

Uses a fake ``predictor_v4`` (the real fit's maths are tested elsewhere); this tier checks the wiring against HA itself.
"""

from __future__ import annotations

import asyncio
import threading
from datetime import timedelta

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.climate_advisor import v4_shadow
from custom_components.climate_advisor.const import V4_FIT_HOUR, V4_FIT_MINUTE, V4_FIT_STAGGER_S
from tests_ha.test_unload_cleanup import _setup_zone


class _FakeEngine:
    """The slice of predictor_v4 the fit path calls. ``fit`` can be held open to model a long fit."""

    V4_STEP_MINUTES = 15

    def __init__(self) -> None:
        self.release = threading.Event()
        self.release.set()
        self.started = threading.Event()
        self.fit_calls = 0

    def samples_from_chart_log(self, entries, *, tz, archive_snapshots=None):
        return list(entries)

    def fit(self, samples, *, primary, sensors, tz, now, **_kw):
        self.fit_calls += 1
        self.started.set()
        assert self.release.wait(10), "test never released the fit"
        return {"primary": primary, "sensors": list(sensors)}

    def to_dict(self, model):
        return {
            "schema_version": 1,
            "fitted_at": "2026-11-06T03:15:00+00:00",
            "primary": model["primary"],
            "sensors": model["sensors"],
            "confidence": "ok",
            "fit": {"n_anchors": 1, "span_days": 5.0, "mae_by_lead": {"4h": 0.7}},
        }


def _install(monkeypatch) -> _FakeEngine:
    engine = _FakeEngine()
    monkeypatch.setattr(v4_shadow, "_predictor", lambda: engine)
    return engine


async def test_nightly_timer_fits_the_zone_and_unload_leaves_nothing(
    hass: HomeAssistant, tmp_path, monkeypatch
) -> None:
    engine = _install(monkeypatch)
    entry = await _setup_zone(hass, tmp_path)
    coordinator = entry.runtime_data
    assert coordinator._v4_store.v4_model is None

    # The real nightly timer fires the fit through HA's own scheduler: 03:15 local plus this zone's stable offset
    # (fit_offset_s, from the entry id, which is new on every run). Firing at 03:15:01 only reached the timer when
    # the wall clock happened to sit between 03:15 and the zone's fit time.
    now = dt_util.now()
    off = v4_shadow.fit_offset_s(entry.entry_id, V4_FIT_STAGGER_S)
    fire = now.replace(hour=V4_FIT_HOUR, minute=V4_FIT_MINUTE, second=0, microsecond=0) + timedelta(seconds=off)
    if fire <= now:
        fire += timedelta(days=1)
    async_fire_time_changed(hass, fire + timedelta(seconds=1))
    await hass.async_block_till_done()
    # The fit runs as a BACKGROUND task (HA cancels it on unload), which async_block_till_done does not wait for:
    # under load the assertions below used to run before the executor fit had started. Wait for its completion
    # (bounded, event-driven), then assert exactly what this test always proved.
    for _ in range(400):
        if engine.fit_calls and not coordinator._v4_fit_running:
            break
        await asyncio.sleep(0.05)
        await hass.async_block_till_done()
    assert engine.fit_calls == 1
    assert coordinator._v4_store.v4_model["confidence"] == "ok"
    assert coordinator._v4_fit_running is False

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED
    # verify_cleanup (autouse): no lingering timer, task or thread


async def test_unload_during_a_running_fit_drops_its_result_and_cancels_the_task(
    hass: HomeAssistant, tmp_path, monkeypatch
) -> None:
    engine = _install(monkeypatch)
    entry = await _setup_zone(hass, tmp_path)
    coordinator = entry.runtime_data

    engine.release.clear()  # the next fit blocks in the executor
    assert coordinator._v4_start_fit("nightly") is True
    task = coordinator._v4_fit_task
    assert task is not None and task in entry._background_tasks  # HA cancels it on unload instead of waiting a minute
    await hass.async_add_executor_job(engine.started.wait, 5)
    assert coordinator._v4_start_fit("nightly") is False  # never two at once

    assert await hass.config_entries.async_unload(entry.entry_id)
    engine.release.set()  # the executor thread now finishes; its result has nowhere to go
    await hass.async_block_till_done()
    assert task.done()
    assert coordinator._v4_store.v4_model is None
    assert engine.fit_calls == 1


async def test_prediction_accuracy_needs_a_login_and_serves_a_logged_in_client(
    hass: HomeAssistant, tmp_path, hass_client_no_auth, hass_client, monkeypatch
) -> None:
    _install(monkeypatch)
    entry = await _setup_zone(hass, tmp_path)

    anonymous = await hass_client_no_auth()
    resp = await anonymous.get("/api/climate_advisor/prediction_accuracy")
    assert resp.status == 401

    client = await hass_client()
    resp = await client.get(
        "/api/climate_advisor/prediction_accuracy", params={"zone": entry.entry_id, "range": "6h", "lead": "1h"}
    )
    assert resp.status == 200
    body = await resp.json()
    assert body["zone"] == entry.entry_id and body["range"] == "6h" and body["lead"] == "1h"
    # a fresh zone: an empty state, not an error. Since Issue #1400 the chart log's own rows are points too (the actual
    # line, v3 and "no change" are scored on their own), so only the predictions are absent.
    assert all("v4" not in p for p in body["points"]) and body["model"]["confidence"] == "none"
    assert body["stats"]["n"] == 0 and body["stats"]["v4_mae"] is None
    assert body["sensors"][0]["id"] == "_ca"

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_chart_data_carries_the_status_chart_v2_keys_and_the_engine_block(
    hass: HomeAssistant, tmp_path, hass_client, monkeypatch
) -> None:
    """Issue #1230 R2 on real HA: chart_data adds per-sensor lines, the v4 block and the prediction-engine block."""
    import json
    from pathlib import Path

    from custom_components.climate_advisor.const import V4_BACKTEST_FILE
    from custom_components.climate_advisor.storage_paths import resolve_entry_scoped_path

    _install(monkeypatch)
    entry = await _setup_zone(hass, tmp_path)
    coordinator = entry.runtime_data
    climate = coordinator.config["climate_entity"]
    coordinator._chart_log.append(
        hvac="idle",
        fan=False,
        indoor=70.0,
        outdoor=50.0,
        indoor_sensors={climate: 70.0, "sensor.bedroom": 66.0},
    )
    client = await hass_client()

    resp = await client.get("/api/climate_advisor/chart_data", params={"entry_id": entry.entry_id, "range": "24h"})
    assert resp.status == 200
    body = await resp.json()
    # additive keys, every old key still there
    for key in ("predicted_indoor", "forecast_outdoor", "actual_indoor", "actual_outdoor", "state_log", "unit"):
        assert key in body, key
    assert {climate, "sensor.bedroom"} <= set(body["actual_indoor_sensors"])
    assert {climate, "sensor.bedroom"} <= {m["id"] for m in body["indoor_sensors"]}
    assert body["actual_indoor_sensors"]["sensor.bedroom"][-1]["temp"] == 66.0
    assert all("indoor_sensors" not in e for e in body["state_log"])
    # a fresh zone: v4 (the default primary engine) has nothing to draw yet, says so, and the page shows the schedule
    assert body["v4"]["ready"] is False and body["v4"]["reason"] == "no_model"
    assert (
        body["v4"]["past"] == {}
        and body["v4"]["future"] == {}
        and body["v4"]["leads"] == ["1h", "4h", "12h", "24h", "48h", "72h", "120h"]
    )
    engines = body["prediction_engines"]
    assert engines["primary"] == "v4" and engines["shadow"] == "none"
    assert engines["fallback"] is True and engines["primary_state"] == "learning" and engines["text"]
    assert "schedule_estimate" in body

    # a published backtest is information only: it neither hides nor shows anything (read in the executor)
    path = resolve_entry_scoped_path(Path(hass.config.config_dir), V4_BACKTEST_FILE, entry.entry_id)
    path.write_text(
        json.dumps({"gate_summary": {"ready": True, "passed": 6, "scored": 6, "total": 6}}), encoding="utf-8"
    )
    resp = await client.get("/api/climate_advisor/chart_data", params={"entry_id": entry.entry_id, "range": "24h"})
    body = await resp.json()
    assert "scores" not in body["v4"]  # Issue #1495
    assert body["v4"]["ready"] is False and body["v4"]["reason"] == "no_model"  # still no model: nothing invented
    assert body["v4"]["corrected_outdoor"] == {"past": [], "future": []}  # no model yet: nothing invented

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_a_ca_only_model_is_visible_on_the_chart_and_the_accuracy_page(
    hass: HomeAssistant, tmp_path, hass_client, monkeypatch
) -> None:
    """Issue #1400 on real HA: the live 0.9.4 shape (primary "_ca", sensors ["_ca"], empty archive, no backtest).

    Occupant view: the engine making Zone 1's decisions must show a line on Status, and the accuracy page must score
    today's prediction (v3) and "no change" even before v4 has archived anything.
    """
    _install(monkeypatch)
    entry = await _setup_zone(hass, tmp_path)
    coordinator = entry.runtime_data
    now = dt_util.now()
    for k in range(16, 0, -1):
        coordinator._chart_log.append(
            hvac="idle",
            fan=False,
            indoor=68.0 + 0.1 * (k % 4),
            outdoor=50.0,
            pred_indoor=69.0,
            ts=(now - timedelta(minutes=30 * k)).isoformat(),
        )
    coordinator._v4_store.v4_model = {
        "schema_version": 1,
        "fitted_at": now.isoformat(),
        "primary": "_ca",
        "sensors": ["_ca"],
        "confidence": "ok",
        "fit": {"n_anchors": 50, "span_days": 1.0, "mae_by_lead": {"4h": 0.7}},
    }
    future = [(now + timedelta(minutes=15 * (k + 1)), 68.5) for k in range(96)]
    coordinator._v4_last_future = {
        "at": now.isoformat(),
        "predictions": {"_ca": future},
        "corrected": [],
        "baseline": {"_ca": future},
    }
    client = await hass_client()

    resp = await client.get("/api/climate_advisor/chart_data", params={"entry_id": entry.entry_id, "range": "24h"})
    assert resp.status == 200
    v4 = (await resp.json())["v4"]
    assert v4["ready"] is True and v4["sensors"] == ["_ca"]
    assert v4["future"]["_ca"] and v4["baseline"]["_ca"] and "_ca" in v4["breaks"]

    # the archive is empty: the page still scores v3 and "no change", and lists "_ca" once
    resp = await client.get(
        "/api/climate_advisor/prediction_accuracy", params={"zone": entry.entry_id, "range": "24h", "lead": "4h"}
    )
    assert resp.status == 200
    body = await resp.json()
    assert [s["id"] for s in body["sensors"]].count("_ca") == 1
    stats = body["stats"]
    assert stats["n"] == 0 and stats["v4_mae"] is None
    assert stats["n_v3"] > 0 and stats["v3_mae"] is not None and stats["flat_mae"] is not None
    assert body["points"]

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
