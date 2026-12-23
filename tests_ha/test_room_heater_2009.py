"""The assistant's room advice for one heater without ducts (Issue #2009), against real Home Assistant imports.

The household asks why the bedroom is cold: the answer explains it, with the measured gap and the Target offset, and
never names a register, valve or damper the home does not have. The payload side is ``tests/test_room_heater_2009.py``.
"""

from __future__ import annotations

import re
from typing import Any

import pytest

from custom_components.climate_advisor import llm


def _payload(season: str, advice: str, gap: float, system: str = "room_heater") -> dict[str, Any]:
    room = {
        "id": "r1",
        "name": "Bedroom",
        "between_runs": {"d7": {"gap": gap, "hours": 8.0, "learning": False}},
        "heating": None,
        "cooling": None,
        season: {"hours": 8.0, "offset": -2.0, "advice": advice, "caution": None},
    }
    return {"unit": "fahrenheit", "heating_system": system, "rooms": [room], "suggestions": []}


@pytest.mark.parametrize(("advice", "gap"), [("cooler_is_normal", -2.0), ("warmer_is_normal", 2.0)])
def test_the_gap_is_explained_without_hardware_words(advice: str, gap: float) -> None:
    out = llm.register_advice(_payload("heating", advice, gap))
    assert out is not None
    item = out["rooms"][0]
    assert "normal" in item["advice"] and "Target offset" in item["advice"] and "2.0" in item["why"]
    assert "change_first" not in item and "caution" not in item
    assert not re.search(r"register|valve|damper|vent\b", str(out["rooms"]) + out["note"], re.I), out


def test_a_zone_that_also_cools_keeps_the_register_note() -> None:
    out = llm.register_advice(_payload("cooling", "open_more", 2.0))
    assert out is not None and "register" in out["rooms"][0]["advice"]
    assert out["note"].startswith("One heater") and "never moves a register" in out["note"]


@pytest.mark.parametrize("system", ["forced_air", "radiators", "underfloor"])
def test_the_other_systems_never_get_the_one_heater_note(system: str) -> None:
    out = llm.register_advice(_payload("heating", "open_more", -2.0, system))
    assert out is not None and out["note"].startswith("Advice only.") and "One heater" not in str(out)
