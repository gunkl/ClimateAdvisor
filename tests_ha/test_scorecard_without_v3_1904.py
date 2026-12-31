"""Issue #1904 on real Home Assistant: the "How each model has scored" table with v3 turned off.

Occupant view: a zone whose prediction engines are the Standard model (v4) and no comparison engine never runs v3, so
there are no v3 predictions. The table used to compare v4 against that missing v3, leaving every row "not scored yet"
and the verdict at "beats both v3 and no change in 0 of 0 rows". Through HA's own HTTP view the rows are now judged
against "no change" only and the summary says no scored row had v3.
"""

from __future__ import annotations

from datetime import timedelta

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.climate_advisor.v4_archive import slot_key
from tests_ha.test_unload_cleanup import _setup_zone
from tests_ha.test_v4_shadow_1230 import _install


def _indoor(ts) -> float:
    return round(68.0 + 2.0 * ((ts.hour + ts.minute / 60) / 24.0 - 0.5), 2)


async def test_v3_off_rows_are_judged_against_no_change_only(
    hass: HomeAssistant, tmp_path, hass_client, monkeypatch
) -> None:
    _install(monkeypatch)
    entry = await _setup_zone(hass, tmp_path)
    coordinator = entry.runtime_data
    assert not coordinator.predictions.engine_running("v3")  # default: v4 main, no comparison engine
    now = dt_util.now()
    # 5 days of 30-minute rows, heating 06-08 every day (heating days), no v3 prediction (pred_indoor) logged
    for k in range(5 * 48, 0, -1):
        ts = now - timedelta(minutes=30 * k)
        coordinator.chart.log.append(
            hvac="heating" if 6 <= ts.hour < 8 else "idle",
            fan=False,
            indoor=_indoor(ts),
            outdoor=40.0,
            ts=ts.isoformat(),
        )
        coordinator.v4.archive.put("_ca", slot_key(ts), "4h", round(_indoor(ts) + 0.2, 2))

    client = await hass_client()
    resp = await client.get(
        "/api/climate_advisor/prediction_accuracy", params={"zone": entry.entry_id, "range": "24h", "lead": "4h"}
    )
    assert resp.status == 200
    body = await resp.json()
    summary = body["gate_summary"]
    row = next(r for r in body["gate"] if r["season"] == "heating" and r["lead"] == "4h")
    assert row["v3_state"] == "off" and row["v3"] is None and row["beats_v3"] is None
    assert row["scored"] is True and row["beats_flat"] is True and row["pass"] is True
    assert summary["with_v3"] == 0 and summary["scored"] >= 1 and summary["passed"] >= 1

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
