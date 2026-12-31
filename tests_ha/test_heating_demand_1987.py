"""Real-HA test for Issue #1987: the Heating demand sensor.

Occupant story: a heat pump with an adjustable water temperature. The zone's Heating demand sensor is empty and says it
is still learning; once the house is learned it shows a percentage an automation can follow, rising when the room falls
behind, holding its number while a window is open, and the assistant can explain it. Real integration, real Home
Assistant; only the learned model is put in place instead of waiting a week for it.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from custom_components.climate_advisor.current_hold import active_thresholds_for
from custom_components.climate_advisor.heating_demand import CHECK_KEY

pytestmark = [pytest.mark.house, pytest.mark.unit_sensitive]

_KEY = "heating_demand"
_HOUSE = {
    "contacts": ["window"],
    "startup": "settled",
    "profile": "scripted",
    "start": datetime(2026, 1, 15, 14, 0, tzinfo=UTC),
    "initial_indoor_f": 70.0,
    "outdoor_f": 35.0,
    "high_f": 40.0,
    "low_f": 28.0,
    "initial_hvac_mode": "heat",
    "ca_config": {"sensor_debounce_seconds": 30},
}
_MODEL = {
    "confidence": "low",
    "fitted_at": "2026-01-15T03:15:00+00:00",
    # no sun: the expected number does not depend on the hour
    "house": {
        "a_o": 0.05,
        "a_w": 0.1,
        "a_f": 0.3,
        "c_hm": 0.4,
        "c_mh": 0.1,
        "s": 0.0,
        "phase": 3.0,
        "q_h": 4.0,
        "q_c": 4.0,
    },
    CHECK_KEY: {"days": 7, "error_pts": 2.1, "flat_out_share": 0.0},
}


def _expected(house) -> float:
    c = house.coordinator
    target = active_thresholds_for(c)["heat"]
    raw = 100 * 0.05 * (target - c._last_outdoor_temp) / 4.0 + 20 * (target - c.readings.indoor_temp())
    return min(100.0, max(0.0, raw))


async def test_empty_until_learned_then_follows_the_house(make_house) -> None:
    house = await make_house(**_HOUSE)
    try:
        for _ in range(36):
            await house.advance(seconds=10)  # past the start-up window
        st = house.sensor(_KEY)
        assert st.state == "unknown", st
        assert st.attributes["learning"] is True and st.attributes["reason"] == "house_not_learned", st
        assert st.attributes["unit_of_measurement"] == "%" and st.attributes["state_class"] == "measurement", st

        house.coordinator.v4.store.v4_model = dict(_MODEL)
        await house.advance(minutes=6)  # the 5-minute tick re-reads it
        st = house.sensor(_KEY)
        assert float(st.state) == pytest.approx(_expected(house), abs=1), st
        assert st.attributes["reason"] == "learned" and st.attributes["recent_error"] == 2.1, st

        warm = float(st.state)
        house.set_indoor(68.0)
        await house.advance(minutes=6)
        st = house.sensor(_KEY)
        assert float(st.state) == pytest.approx(_expected(house), abs=1), st
        assert float(st.state) > warm

        shown = st.state
        await house.open("window")
        house.set_indoor(64.0)
        await house.advance(minutes=6)
        st = house.sensor(_KEY)
        assert (st.state, st.attributes["reason"]) == (shown, "held_window_open"), st
    finally:
        await house.close()
