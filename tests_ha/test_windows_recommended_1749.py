"""Real-HA test for Issue #1749: the Windows recommended binary sensor follows the plan on real Home Assistant.

Occupant story: Climate Advisor's window advice used to be readable only as text (Your Next Action, the briefing, the
dashboard's Next 24 hours). The Windows recommended sensor says it as ``on`` / ``off`` with the plan's next open and
close, so an automation can announce "open the windows" or drive an opener. Real recorded days of Zone 1 (a warm
windows day, a mild windows day, a day the sim house heats) and a synthetic hot day are replayed through the real
coordinator; at every half hour the sensor must be the same answer the Next Action card, the dashboard's
window strip and the plan's own steps give, in every zone setup that changes the plan (observe-only, heating-only,
cooling-only, a humid night).

The recorded inputs are temperatures and window edges only (``tests_ha/data/zone1_variant_days.json``).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from custom_components.climate_advisor.timeline_surfaces import WINDOWS_REASONS, strip_covers
from tests_ha.house.builder import CA_DOMAIN

pytestmark = pytest.mark.house

_DATA = json.loads((Path(__file__).parent / "data" / "zone1_variant_days.json").read_text(encoding="utf-8"))
_DAYS = {d["date"]: d for d in _DATA["days"]}
_KEY = "windows_recommended"

_OPEN_NOW_KEYS = {"timeline.card.open_cooler", "timeline.card.open_briefly", "timeline.card.open_unknown"}
_CLOSED_KEYS = {
    "timeline.card.close_humid",
    "timeline.card.close_hold_heat",
    "timeline.card.close_not_helping",
    "status.next_action.keep_closed_humid",
}


def _synthetic_hot_day() -> dict[str, Any]:
    hourly = []
    for h in range(24):
        outdoor = 83.0 - 13.0 * abs(((h - 16) % 24) - 12 if (h - 16) % 24 > 12 else (h - 16) % 24) / 12.0 * 1.0
        hourly.append({"h": h, "indoor": 76.0, "outdoor": round(max(70.0, min(96.0, outdoor + 13.0)), 1)})
    return {
        "date": "2026-07-20",
        "forecast_high_f": 96.0,
        "forecast_low_f": 70.0,
        "hourly": hourly,
        "occupant_window_edges": [],
    }


_DAYS["hot"] = _synthetic_hot_day()


def _humid(self: Any, now: Any = None) -> Any:  # noqa: ARG001 - stands in for coordinator._humid_blocks
    return SimpleNamespace(blocks=True, reason="ceiling", indoor_dp_f=55.0, outdoor_dp_f=67.0, ceiling_f=65.0)


def _state_of(house: Any, key: str = _KEY) -> Any:
    return house.sensor(key)


def _assert_sensor_agrees(house: Any, *, label: str, seen: dict[str, Any]) -> None:
    from homeassistant.util import dt as dt_util

    c = house.coordinator
    now = dt_util.now()
    st = _state_of(house)
    tl = c._surface_timeline()
    if tl is None:
        assert st.state == "unavailable", (label, now, st.state)  # no plan yet: unavailable
        seen["unavailable"] += 1
        return
    reco = c.windows_recommendation()
    assert reco is not None, (label, now)
    assert st.state == ("on" if reco.on else "off"), (label, f"{now:%H:%M}", st.state, reco)
    attrs = st.attributes
    assert attrs["reason"] == reco.reason and reco.reason in WINDOWS_REASONS
    assert attrs["planned_today"] is reco.planned_today
    assert attrs["next_open"] == (reco.next_open.isoformat() if reco.next_open else None)
    assert attrs["next_close"] == (reco.next_close.isoformat() if reco.next_close else None)

    # --- the Next Action card ---------------------------------------------------------------------------------
    windows_open = c._any_sensor_open()
    card = c._compute_next_action(
        c._current_classification,
        indoor_temp=c._get_indoor_temp(),
        outdoor_temp=getattr(c, "_last_outdoor_temp", None),
        windows_physically_open=windows_open,
        ae=c.automation_engine,
    )
    key = card.msg.key if getattr(card, "msg", None) is not None else ""
    if key in _OPEN_NOW_KEYS:
        assert st.state == "on", (label, f"{now:%H:%M}", key)
        seen["card_open"] += 1
    if key in _CLOSED_KEYS or "held.direction_veto" in key:
        assert st.state == "off", (label, f"{now:%H:%M}", key)
        seen["card_closed"] += 1

    # --- the dashboard's body: the strip, and the plan's own window steps ------------------------------------------
    payload = c.timeline_payload()
    assert payload is not None
    in_strip = strip_covers(payload["strips"], "windowsplan", now)
    if st.state == "on":
        assert in_strip, (label, f"{now:%H:%M}", "on outside the dashboard's window strip")
    elif in_strip:  # off while the plan strip shows a period: only the card's live "close" rule (windows open)
        assert windows_open and reco.reason in ("humid_outside", "warming_outside", "too_cool"), (label, reco)
    held_opens = {
        s["ts"] for s in payload["steps"] if s["kind"] == "windows_open" and s["meta"].get("status") == "held"
    }
    open_steps = sorted(
        datetime.fromisoformat(s["ts"])
        for s in payload["steps"]
        if s["kind"] == "windows_open" and s["ts"] not in held_opens and datetime.fromisoformat(s["ts"]) > now
    )
    close_steps = sorted(
        datetime.fromisoformat(s["ts"])
        for s in payload["steps"]
        if s["kind"] == "windows_close" and datetime.fromisoformat(s["ts"]) > now
    )
    if reco.next_open is not None:
        assert reco.next_open == open_steps[0], (label, reco.next_open, open_steps)
    else:
        assert not open_steps, (label, open_steps)
    if reco.next_close is not None:
        assert reco.next_close in close_steps, (label, reco.next_close, close_steps)
    seen[st.state] += 1
    seen["reasons"].add(reco.reason)


async def _replay(make_house: Any, day: str, *, ca_config: dict | None = None, before: Any = None) -> dict[str, Any]:
    rec = _DAYS[day]
    y, m, d = (int(x) for x in rec["date"].split("-"))
    hourly = {h["h"]: h for h in rec["hourly"]}
    start = datetime(y, m, d, 5, 45, tzinfo=UTC)
    edges = [(tuple(int(x) for x in t.split(":")), kind) for t, kind in rec["occupant_window_edges"]]
    first = hourly[5]
    house = await make_house(
        fan="whf",
        contacts=["window"],
        startup="settled",
        start=start,
        profile="scripted",
        initial_indoor_f=float(first["indoor"]),
        outdoor_f=float(first["outdoor"]),
        high_f=float(rec["forecast_high_f"]),
        low_f=float(rec["forecast_low_f"]),
        initial_hvac_mode="off",
        ca_config={"sleep_time": "20:30", "wake_time": "06:30", "sensor_debounce_seconds": 60, **(ca_config or {})},
    )
    if before is not None:
        await before(house)
    seen: dict[str, Any] = {"on": 0, "off": 0, "unavailable": 0, "card_open": 0, "card_closed": 0, "reasons": set()}
    pending = [(hm, kind) for hm, kind in edges if hm >= (5, 45)]
    if any(hm < (5, 45) and kind == "open" for hm, kind in edges) and not any(
        hm < (5, 45) and kind == "close" for hm, kind in edges
    ):
        await house.open("window")
    from homeassistant.util import dt as dt_util

    for half_hour in range(36):  # 06:00 .. 23:30
        slot = 6 * 60 + 30 * half_hour
        hour = slot // 60
        rec_h = hourly[hour]
        house.set_outdoor(
            float(rec_h["outdoor"]), high_f=float(rec["forecast_high_f"]), low_f=float(rec["forecast_low_f"])
        )
        house.set_indoor(float(rec_h["indoor"]))
        while pending and pending[0][0] <= (hour, (slot % 60) + 29):
            (_hm, kind) = pending.pop(0)
            await (house.open("window") if kind == "open" else house.close_contact("window"))
        # Sampled five minutes after the half hour: the live readings were set at the half hour, and the entity re-reads
        # them at the coordinator's 5-minute tick (the cycle writes every entity at its own 30-minute mark).
        gap = (datetime(y, m, d, hour, slot % 60, tzinfo=UTC) + timedelta(minutes=5) - dt_util.now()).total_seconds()
        if gap > 0:
            await house.advance(seconds=gap)
        _assert_sensor_agrees(house, label=f"{day}/{ca_config}", seen=seen)
    seen["house"] = house
    return seen


# --- the entity exists while the zone is loaded and goes with it ------------------------------------------------


async def test_entity_is_created_on_setup_and_removed_on_unload(make_house) -> None:
    from homeassistant.helpers import entity_registry as er

    house = await make_house(units="us", profile="scripted", initial_indoor_f=72.0)
    await house.advance(minutes=35)
    hass, entry_id = house.hass, house.ca_entry.entry_id
    reg = er.async_get(hass)
    entry = reg.async_get_entity_id("binary_sensor", CA_DOMAIN, f"{entry_id}_{_KEY}")
    assert entry is not None, "the zone creates the Windows recommended binary sensor"
    assert entry == "binary_sensor.house_windows_recommended"
    rec = reg.async_get(entry)
    assert rec.entity_category is None and rec.disabled_by is None
    assert rec.translation_key == _KEY and rec.device_id is not None
    assert hass.states.get(entry).attributes["friendly_name"] == "House Windows recommended"
    assert hass.states.get(entry).state in ("on", "off", "unavailable")

    assert await hass.config_entries.async_unload(entry_id)
    await hass.async_block_till_done()
    gone = hass.states.get(entry)
    assert gone is None or gone.state == "unavailable"  # the platform is unloaded: nothing serves the entity


async def test_unavailable_before_the_first_plan_then_follows_it(make_house) -> None:
    house = await make_house(
        units="us",
        profile="scripted",
        initial_indoor_f=72.0,
        outdoor_f=None,
        weather=False,
        startup="cold",
    )
    c = house.coordinator
    assert c._surface_timeline() is None, "precondition: no plan yet (no forecast)"
    st = house.sensor(_KEY)
    assert st.state == "unavailable"


# --- the sensor follows the plan through one window period ---------------------------------------------------------


async def test_state_goes_on_at_the_plans_open_step_and_off_at_its_close_step(make_house) -> None:
    """A recorded mild windows day (2026-10-03): off, on at the plan's open, off again at its close, to the second."""
    from homeassistant.util import dt as dt_util

    rec = _DAYS["2026-10-03"]
    # 05:47, not on the 5-minute grid: the 5-minute tick then never lands on the plan's 06:30 / 08:00 steps, so only
    # the entity's own timer can flip the state on time
    start = datetime(2026, 10, 3, 5, 47, tzinfo=UTC)
    hourly = {h["h"]: h for h in rec["hourly"]}
    house = await make_house(
        fan="whf",
        contacts=["window"],
        startup="settled",
        start=start,
        profile="scripted",
        initial_indoor_f=float(hourly[5]["indoor"]),
        outdoor_f=float(hourly[5]["outdoor"]),
        high_f=float(rec["forecast_high_f"]),
        low_f=float(rec["forecast_low_f"]),
        initial_hvac_mode="off",
        ca_config={"sleep_time": "20:30", "wake_time": "06:30", "sensor_debounce_seconds": 60},
    )
    c = house.coordinator
    house.set_outdoor(float(hourly[6]["outdoor"]), high_f=rec["forecast_high_f"], low_f=rec["forecast_low_f"])
    house.set_indoor(75.0)  # warm enough that the outside air helps for the whole period
    await house.advance(minutes=20)  # 06:07: the plan is made
    st = house.sensor(_KEY)
    assert st.state == "off" and st.attributes["planned_today"] is True
    opened = datetime.fromisoformat(st.attributes["next_open"])
    closed = datetime.fromisoformat(st.attributes["next_close"])
    assert dt_util.now() < opened < closed and opened.date() == closed.date() == dt_util.now().date()
    tl_steps = {s.kind.value: s.ts for s in c._surface_timeline().steps if s.kind.value.startswith("windows_")}
    assert opened == tl_steps["windows_open"] and closed == tl_steps["windows_close"]  # the plan's own steps

    # one second before the plan's open step: still off; at the step: on (the entity's own timer, not a cycle)
    await house.advance_to(opened - timedelta(seconds=1))
    assert house.sensor(_KEY).state == "off"
    await house.advance_to(opened + timedelta(seconds=1))
    on = house.sensor(_KEY)
    assert on.state == "on" and on.attributes["reason"] == "cooler_outside"
    assert on.attributes["next_close"] == closed.isoformat() and on.attributes["next_open"] is None
    await house.advance_to(closed - timedelta(seconds=1))
    assert house.sensor(_KEY).state == "on"
    await house.advance_to(closed + timedelta(seconds=1))
    off = house.sensor(_KEY)
    assert off.state == "off" and off.attributes["reason"] == "none" and off.attributes["next_close"] is None


async def test_a_live_reading_that_turns_the_air_against_the_house_reaches_the_sensor_at_the_next_tick(
    make_house,
) -> None:
    """Between two cycles the house cools to the floor: the plan's period runs but opening would no longer help."""
    from homeassistant.util import dt as dt_util

    rec = _DAYS["2026-10-03"]
    hourly = {h["h"]: h for h in rec["hourly"]}
    house = await make_house(
        fan="whf",
        contacts=["window"],
        startup="settled",
        start=datetime(2026, 10, 3, 5, 47, tzinfo=UTC),  # cycles at :17 and :47, ticks every 5 minutes from :52
        profile="scripted",
        initial_indoor_f=float(hourly[5]["indoor"]),
        outdoor_f=float(hourly[5]["outdoor"]),
        high_f=float(rec["forecast_high_f"]),
        low_f=float(rec["forecast_low_f"]),
        initial_hvac_mode="off",
        ca_config={"sleep_time": "20:30", "wake_time": "06:30", "sensor_debounce_seconds": 60},
    )
    house.set_indoor(75.0)
    await house.advance_to(datetime(2026, 10, 3, 6, 40, tzinfo=UTC))
    assert house.sensor(_KEY).state == "on"
    # Issue #1541: under the 70 F heat floor (a real breach, the house "has cooled to the floor"). It was 71 F, inside
    # the floor's heat margin; that no longer arms heat on a hot day, so the thermostat kept cooling and the direction
    # rule did not veto ("too_cool" needs the thermostat holding heat). Under the floor outside air that is not
    # warmer than the house no longer helps: reason "warming_outside".
    house.set_indoor(68.0)  # the house is under its heat floor: cooler air no longer helps (direction rule fails)
    await house.advance_to(datetime(2026, 10, 3, 6, 44, tzinfo=UTC))  # one tick (06:42) later, before the 06:47 cycle
    assert dt_util.now().minute == 44
    st = house.sensor(_KEY)
    assert st.state == "off" and st.attributes["reason"] == "warming_outside"
    house.set_indoor(75.0)
    await house.advance_to(datetime(2026, 10, 3, 6, 54, tzinfo=UTC))
    assert house.sensor(_KEY).state == "on"  # and back, at a tick again


async def test_heat_armed_by_a_breach_keeps_the_too_cool_veto_at_the_floor_margin(
    make_house,
) -> None:
    """Heat armed by a breach, house back at the floor margin: the 'too_cool' veto still reaches the sensor (#1541)."""

    rec = _DAYS["2026-10-03"]
    hourly = {h["h"]: h for h in rec["hourly"]}
    house = await make_house(
        fan="whf",
        contacts=["window"],
        startup="settled",
        start=datetime(2026, 10, 3, 5, 47, tzinfo=UTC),  # cycles at :17 and :47, ticks every 5 minutes from :52
        profile="scripted",
        initial_indoor_f=float(hourly[5]["indoor"]),
        outdoor_f=float(hourly[5]["outdoor"]),
        high_f=float(rec["forecast_high_f"]),
        low_f=float(rec["forecast_low_f"]),
        initial_hvac_mode="off",
        ca_config={"sleep_time": "20:30", "wake_time": "06:30", "sensor_debounce_seconds": 60},
    )
    house.set_indoor(75.0)
    await house.advance_to(datetime(2026, 10, 3, 6, 40, tzinfo=UTC))
    assert house.sensor(_KEY).state == "on"
    # Issue #1541: heat is armed by a real breach (68 F, under the 70 F floor); the house then recovers to 71 F,
    # inside the floor's heat margin. The thermostat holds heat (the margin keeps the current family), so cooler
    # outdoor air no longer helps: the live "too_cool" veto still reaches the sensor at a tick.
    house.set_indoor(68.0)
    await house.advance_to(datetime(2026, 10, 3, 6, 44, tzinfo=UTC))
    assert house.thermostat.mode == "heat", "precondition: the breach armed heat"
    house.set_indoor(71.0)
    await house.advance_to(datetime(2026, 10, 3, 6, 48, tzinfo=UTC))  # past the 06:47 tick
    st = house.sensor(_KEY)
    assert house.thermostat.mode == "heat"
    assert st.state == "off" and st.attributes["reason"] == "too_cool"


# --- agreement with the timeline across representative days -----------------------------------------------------------

_SCENARIOS = [
    pytest.param("2026-10-03", None, None, id="mild-windows-day"),
    pytest.param("2026-10-15", None, None, id="warm-windows-day"),
    pytest.param("2026-11-01", None, None, id="cold-day-heats"),
    pytest.param("hot", None, None, id="hot-day"),
    pytest.param("2026-10-03", {"hvac_season": "heat_only"}, None, id="heat-only"),
    pytest.param("2026-10-03", {"hvac_season": "cool_only"}, None, id="cool-only"),
    pytest.param("2026-10-03", None, "observe_only", id="observe-only"),
    pytest.param("2026-10-03", None, "humid", id="humid-night"),
]


@pytest.mark.parametrize(("day", "ca_config", "variant"), _SCENARIOS)
async def test_sensor_agrees_with_card_strips_and_plan_all_day(
    make_house, monkeypatch, day, ca_config, variant
) -> None:
    before = None
    if variant == "observe_only":

        async def before(house: Any) -> None:
            await house.set_automation(False)

    if variant == "humid":
        from custom_components.climate_advisor.coordinator import ClimateAdvisorCoordinator

        monkeypatch.setattr(ClimateAdvisorCoordinator, "_humid_blocks", _humid)
    seen = await _replay(make_house, day, ca_config=ca_config, before=before)
    house = seen.pop("house")
    assert seen["on"] + seen["off"] + seen["unavailable"] == 36
    if variant == "observe_only":
        assert house.coordinator.automation_enabled is False
    if day == "2026-10-03" and variant is None and ca_config is None:
        # not vacuous: the day really had a recommended period, and the card agreed with it
        assert seen["on"] > 0 and seen["off"] > 0 and seen["card_open"] > 0, seen
        assert "cooler_outside" in seen["reasons"], seen
    if variant == "humid":
        assert seen["on"] == 0, seen  # humid air never helps: never recommended
        assert "humid_outside" in seen["reasons"] and seen["card_closed"] > 0, seen
    if day == "hot":
        # a hot day's only recommended time is the cool night air (the synthetic night is cooler than the house)
        assert seen["off"] >= 30 and seen["on"] == seen["card_open"], seen
    if ca_config == {"hvac_season": "heat_only"}:
        # a heating-only zone has no use for cool outside air: so it is never recommended
        assert seen["on"] == 0, seen


# --- Climate Advisor's own entities are not offered as contacts or occupancy toggles -------------------------------


@pytest.mark.parametrize(
    ("step", "keys"),
    [
        ("sensors", ["door_window_sensors"]),
        ("occupancy", ["home_toggle_entity", "vacation_toggle_entity", "guest_toggle_entity"]),
    ],
)
async def test_the_pickers_never_offer_the_windows_recommended_sensor(make_house, step, keys) -> None:
    from homeassistant.data_entry_flow import InvalidData

    house = await make_house(units="us", profile="scripted", initial_indoor_f=72.0)
    hass = house.hass
    own = "binary_sensor.house_windows_recommended"
    assert hass.states.get(own) is not None
    result = await hass.config_entries.options.async_init(house.ca_entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": step})
    assert result["step_id"] == step
    found = {str(k): v for k, v in result["data_schema"].schema.items()}
    for key in keys:
        selector = next(v for k, v in found.items() if k == key)
        assert own in selector.config["exclude_entities"], key
    # and a submit that names it is refused by the form
    key = keys[0]
    value: Any = [own] if key == "door_window_sensors" else own
    with pytest.raises(InvalidData):
        await hass.config_entries.options.async_configure(result["flow_id"], {key: value})
