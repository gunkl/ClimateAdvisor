"""The README's assistant demo (docs/screenshots/assistant.gif): six questions to Home Assistant's assistant, answered
from the real Climate Advisor tools (``custom_components/climate_advisor/llm.py``) on the made-up house of payloads.py.

Each question runs the tools an AI assistant would call, here with a minimal Home Assistant stand-in, and keeps their
JSON answers. The reply shown is a short plain-English summary written below; every line names the facts it uses
(``evidence``: text that must be in the tool answers) and fills its numbers from them, so a tool answer that changes
makes this script stop with an error instead of showing a reply the tools no longer support.

Usage (from the repository root):
    python tools/docs_screenshots/assistant_demo.py OUT_DIR
    node tools/docs_screenshots/assistant_demo.cjs OUT_DIR docs/screenshots

Writes OUT_DIR/assistant_demo.json; assistant_demo.cjs turns it into assistant.gif (needs ffmpeg).
"""

import asyncio
import json
import sys
import types
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import payloads as house  # noqa: E402  (the made-up house; also installs the Home Assistant stubs)

QUESTION_ABOUT = "What does Climate Advisor do?"
QUESTION_PLAN = "What's my Climate Advisor plan for today?"
QUESTION_FIREPLACE = "How do I configure a fireplace in Climate Advisor?"
QUESTION_MISSING = "What have I not configured in Climate Advisor?"
QUESTION_ROOMS = "What does room steering report, and should I adjust any registers?"
# The owner's own wording. The answer comes from the time-of-use feature guide only: Climate Advisor does not know any
# utility's plans, so the reply names no hours, prices or seasons; the user enters the plan's high-rate periods.
QUESTION_TOU = (
    "can you help me build an automation integration to work with PG&E and my TOU-B power plan in San Francisco, CA?"
)
CLIMATE = "climate.thermostat"
# The made-up house's setup: doors and windows, home/away and guest toggles, four rooms (two steer for heating, the
# bedroom at night), a bedroom sensor and an energy rate. No fireplace, whole-house fan, ventilator, outdoor-air block,
# second thermostat or time-of-use schedule. The guest toggle was renamed in Home Assistant: check_setup's problem.
DOORS = ["binary_sensor.front_door", "binary_sensor.patio_door", "binary_sensor.kitchen_window"]
HOME_TOGGLE = "binary_sensor.anyone_home"
GUEST_TOGGLE = "input_boolean.guest_mode"
ROOM_STEERING = {
    house.LIV: {"drives": "heat"},
    house.KIT: {"drives": "heat"},
    house.BED: {"drives": "both", "when": "sleep"},
}
NOT_SET_UP = {"whole_house_fan", "outdoor_air", "ventilator", "fireplace", "two_thermostats", "time_of_use"}
STRINGS = Path("custom_components/climate_advisor/strings.json")


# ------------------------------------------------------------------------------------------------ Home Assistant
# The few Home Assistant pieces llm.py imports that the unit-test stubs leave out, shaped like the real ones.
@dataclass
class _LLMContext:
    platform: str
    context: Any
    language: str | None
    assistant: str | None
    device_id: str | None


@dataclass
class _ToolInput:
    tool_name: str
    tool_args: dict[str, Any]


@dataclass
class _ToolResult:
    data: Any
    error: bool = False


@dataclass
class _ToolAnnotations:
    read_only: bool = False
    destructive: bool = True
    idempotent: bool = False
    open_world: bool = True


@dataclass
class _LLMTools:
    tools: list[Any] = field(default_factory=list)
    prompt: str | None = None


class _Tool:
    name = ""
    description = ""


def _install_llm_stubs() -> None:
    helpers_llm = types.ModuleType("homeassistant.helpers.llm")
    helpers_llm.LLMContext = _LLMContext
    helpers_llm.Tool = _Tool
    helpers_llm.ToolAnnotations = _ToolAnnotations
    helpers_llm.ToolInput = _ToolInput
    helpers_llm.ToolResult = _ToolResult
    components_llm = types.ModuleType("homeassistant.components.llm")
    components_llm.LLMTools = _LLMTools
    ha_component = types.ModuleType("homeassistant.components.homeassistant")
    ha_component.async_should_expose = lambda hass, assistant, entity_id: True
    for name, module in (
        ("homeassistant.helpers.llm", helpers_llm),
        ("homeassistant.components.llm", components_llm),
        ("homeassistant.components.homeassistant", ha_component),
    ):
        sys.modules.setdefault(name, module)


def _flatten(node: Any, prefix: str, out: dict[str, str]) -> dict[str, str]:
    if isinstance(node, dict):
        for k, v in node.items():
            _flatten(v, f"{prefix}.{k}" if prefix else k, out)
    elif isinstance(node, str):
        out[prefix] = node
    return out


# Home Assistant's flat English translations for Climate Advisor, as translation.async_get_translations gives them.
TEXTS = _flatten(json.loads(STRINGS.read_text(encoding="utf-8")), "component.climate_advisor", {})


async def _translations(hass: Any, language: str, category: str, integrations: Any) -> dict[str, str]:
    prefix = f"component.climate_advisor.{category}."
    return {k: v for k, v in TEXTS.items() if k.startswith(prefix)}


def _forecast_today() -> tuple[float, float]:
    """The weather service's high and low for the house's day (its forecast: the outdoor swing plus its bias)."""
    day = house.NOW_L.date()
    start = house.NOW - house.timedelta(hours=house.NOW_L.hour, minutes=house.NOW_L.minute)
    temps = [
        round(house.outdoor_at(start + house.timedelta(hours=h)) + house.SERVICE_BIAS, 1)
        for h in range(24)
        if house.loc(start + house.timedelta(hours=h)).date() == day
    ]
    return max(temps), min(temps)


def _blower_view() -> dict[str, Any]:
    """The Rooms panel's blower view in the coordinator's shape (``balancing`` is None while no run is on)."""
    view = dict(house.ROOMS_PAYLOAD["blower_balance"])
    view["balancing"] = view["balancing"] or None
    view["verdict_now"] = view["verdicts"][view["context"]]["verdict"]
    return view


def _house_hass(states_cls: Any, loaded: Any) -> Any:
    """The made-up house as llm.py sees it: one zone "Main floor", its thermostat and its coordinator's data."""
    status = house.status()
    high, low = _forecast_today()
    data = dict(status)
    data.update(
        {
            "next_human_action": status["next_action"],  # the status API serves it as next_action
            "effective_target_temp": status["ca_target_heat"],  # heating: aiming for the bottom of the comfort range
            "forecast_high": high,
            "forecast_low": low,
        }
    )
    engine = types.SimpleNamespace(
        is_paused_by_door=False, _manual_override_active=False, _grace_active=False, _fan_profile_for=lambda e: None
    )
    coordinator = types.SimpleNamespace(
        data=data,
        _automation_enabled=True,
        automation_engine=engine,
        target_band=types.SimpleNamespace(current_hold_payload=lambda: None),
        blower_balance_view=_blower_view,
    )
    rooms = [{**room, **ROOM_STEERING.get(room["id"], {})} for room in house.ROOMS]
    entry = types.SimpleNamespace(
        entry_id=house.ZONE,
        title="Main floor",
        data={
            "climate_entity": CLIMATE,
            "weather_entity": "weather.home",
            "temp_unit": house.UNIT,
            "fan_mode": "disabled",
            "door_window_sensors": DOORS,
            "home_toggle_entity": HOME_TOGGLE,
            "guest_toggle_entity": GUEST_TOGGLE,
            "rooms": rooms,
            "sleep_indoor_temp_entity": "sensor.bedroom",
            "energy_rate": 0.16,
        },
        options={},
        state=loaded,
        runtime_data=coordinator,
    )
    thermostat = states_cls(
        state="heat",
        attributes={
            "friendly_name": "Thermostat",
            "hvac_action": status["hvac_action"],
            "temperature": status["current_setpoint"],
            "current_temperature": status["indoor_temp"],
            "fan_modes": ["auto", "on"],
        },
    )
    others = {
        **{room["sensor"]: states_cls(state="68.0", attributes={"unit_of_measurement": "°F"}) for room in rooms},
        **{door: states_cls(state="off", attributes={"device_class": "door"}) for door in DOORS},
        HOME_TOGGLE: states_cls(state="on", attributes={}),
        "weather.home": states_cls(state="cloudy", attributes={"supported_features": 5}),  # daily and hourly
    }
    return types.SimpleNamespace(
        config_entries=types.SimpleNamespace(async_entries=lambda domain: [entry]),
        states=types.SimpleNamespace(
            get=lambda entity_id: thermostat if entity_id == CLIMATE else others.get(entity_id)
        ),
        config=types.SimpleNamespace(language="en", units=types.SimpleNamespace(temperature_unit="°F")),
    )


# ------------------------------------------------------------------------------------------------ the replies
def _t(value: float) -> str:
    return f"{value:g}°F"


def _line(text: str, *evidence: str) -> dict[str, Any]:
    return {"text": text, "evidence": list(evidence)}


def _reply_about(answer: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        _line(
            "It runs your thermostat from the weather forecast, your schedule, who's home and your doors and windows.",
            "runs your thermostat from the weather forecast, your daily schedule, occupancy and your door",
        ),
        _line(
            "Each morning it sorts the day (hot to cold), plans it and sends a short briefing.",
            "Each morning it classifies the day (hot, warm, mild, cool or cold), plans it and sends a short briefing",
        ),
        _line(
            "It pauses heating and cooling while a window is open, and uses outdoor air instead of the AC when it can.",
            "It pauses heating and cooling while a door or window is open",
            "instead of the AC when that helps",
        ),
        _line(
            "It learns how your house heats and cools, to time pre-heating, pre-cooling and setbacks.",
            "It learns how your house heats and cools, times pre-heating, pre-cooling and setbacks",
        ),
        _line(
            "Optional: rooms that steer the thermostat, a fireplace, a ventilator, two thermostats, time-of-use rates.",
            "rooms with their own targets that can steer the thermostat, a fireplace, a ventilator, two thermostats, "
            "time-of-use rates",
        ),
    ]


def _reply_plan(answer: dict[str, Any]) -> list[dict[str, Any]]:
    z = answer["zones"][0]
    return [
        _line(f"{z['zone']} is on {z['thermostat_mode']} today, a {z['day_type']} day, holding {_t(z['aiming_for'])}."),
        _line(
            f"It's {_t(z['indoor_temperature'])} inside and {_t(z['outdoor_temperature'])} outside; "
            f"the forecast is {_t(z['forecast_low_today'])} to {_t(z['forecast_high_today'])}."
        ),
        _line(f"Next: {z['next_automation_action']} at {z['next_automation_time']}."),
        _line(f"For you: {z['advice_for_you']}"),
    ]


def _reply_fireplace(answer: dict[str, Any]) -> list[dict[str, Any]]:
    zone = answer["zones"][0]
    return [
        _line(
            f"Set a {answer['label']}: a switch, helper toggle or binary sensor that is on while the fire burns.",
            "A switch, helper toggle or binary sensor that is on while your fireplace or wood stove burns.",
        ),
        _line(
            "While it's on, the house isn't cooled, and heating can also hold at your Away temperature.",
            "While it is on, the house is not cooled; heating can also hold at the Away temperature",
        ),
        _line(
            "No such switch? A template binary sensor works too, from plug power or a temperature rule.",
            "For plug power or a temperature rule, make a template binary sensor and choose it here.",
        ),
        _line(f"Where: {answer['where_to_change']}."),
        _line(f"On {zone['zone']} it's {zone['current_value']} yet.", "not set"),
    ]


def _reply_missing(answer: dict[str, Any]) -> list[dict[str, Any]]:
    zone = answer["zones"][0]
    missing = {f["feature"] for f in zone["features_not_set_up"]}
    # A newer feature the reply does not name leaves it true: the owner picks the demo's content.
    if not missing >= NOT_SET_UP:
        raise SystemExit(f"assistant_demo: check_setup now lists {sorted(missing)} as not set up; update the reply")
    (problem,) = zone["problems"]
    return [
        _line(
            f"{zone['zone']} doesn't use a fireplace, whole-house fan, ventilator, outdoor-air block, second "
            "thermostat or time-of-use rates yet.",
            "Fireplace or wood stove",
            "Whole-house fan",
            "Ventilator (ERV or HRV)",
            "Outdoor air not suitable",
            "Two thermostats in one zone",
            "Time-of-use electricity rates",
        ),
        _line(
            "A whole-house fan would cool with outside air instead of the AC.",
            "runs a whole-house fan instead of the AC",
        ),
        _line(
            "Time-of-use rates: it pre-heats or pre-cools before each high-rate period.",
            "pre-heats or pre-cools before each one",
        ),
        _line(
            "A ventilator: it would say when bringing outdoor air in saves heating or cooling.",
            "when bringing outdoor air in would save heating or cooling",
        ),
        _line(
            f"To fix: the Guest toggle ({GUEST_TOGGLE}) doesn't exist in Home Assistant; choose an existing entity.",
            f"The Guest toggle ({GUEST_TOGGLE}) does not exist in Home Assistant.",
            "Choose an existing entity for this setting",
        ),
    ]


def _reply_rooms(answer: dict[str, Any]) -> list[dict[str, Any]]:
    zone = answer["zones"][0]
    steer = zone["steering"]
    advice = {(a["room"], a["season"]): a for a in zone["register_advice"]["rooms"]}
    office, living = advice[("Office", "heating")], advice[("Living room", "heating")]
    calm = [r for r in ("Kitchen", "Bedroom") if advice[(r, "heating")]["advice"] == "Balanced, leave it as it is"]
    if (
        steer["who_steers"] != "rooms"
        or not (office.get("change_first") and living.get("change_first"))
        or len(calm) != 2
    ):
        raise SystemExit("assistant_demo: describe_zone's steering or register advice changed; update the reply")
    return [
        _line(
            f"{' and '.join(steer['rooms'])} steer now: together {_t(steer['reading'])}, under their "
            f"{_t(steer['held_to'])} target, so the thermostat is set to {_t(steer['thermostat_set_to'])} "
            f"({_t(steer['push'])} warmer).",
            '"who_steers": "rooms"',
        ),
        _line(f"Office first: {office['advice']}. {office['why']}"),
        _line(
            "Go gently there: it already runs 1.7°F warmer while heating.",
            "already runs 1.7°F warmer than the main sensor",
        ),
        _line(f"Then Living room: {living['advice']}. {living['why']}"),
        _line("Kitchen and Bedroom: balanced, leave them as they are.", "Balanced, leave it as it is"),
        _line("Change one or two at a time, and give it a week.", "Change one or two at a time", "give it a week"),
    ]


def _reply_tou(answer: dict[str, Any]) -> list[dict[str, Any]]:
    schedule, lead = answer["steps"][:2]  # later optional steps (e.g. #1984 "During the period") are not in this reply
    help_for = {s["setting"]: s["help"] for step in answer["steps"] for s in step.get("settings", [])}
    zone = answer["zones"][0]
    doc = answer["doc"].rsplit("/", 1)[-1]
    if answer["feature"] != "time_of_use" or any(zone["current_values"][k] != "not set" for k in ("name", "days")):
        raise SystemExit("assistant_demo: explain_setting's time-of-use answer changed; update the reply")
    return [
        _line(
            "Yes, no separate automation needed: Climate Advisor's time-of-use feature pre-heats or pre-cools before "
            "each high-rate period, so less heating or cooling runs during it.",
            "Time-of-use electricity rates",
            "pre-heats or pre-cools before each one",
            "so less heating or cooling runs during it",
        ),
        _line(
            "It doesn't know PG&E's plans, so it needs the days and times of your TOU-B high-rate periods: "
            "take them from your bill or PG&E's website.",
            "The days and times of your high-rate periods.",
        ),
        _line(f"Where: {schedule['where_to_change']}."),
        _line(
            'Add a schedule per high-rate period, up to 5: a Name (e.g. "Summer Peak"), its Days, Starts and Ends.',
            "per high-rate period, up to 5",
            "Summer Peak",
            '"label": "Days"',
            '"label": "Starts"',
            '"label": "Ends"',
        ),
        _line(
            '"TOU changes this setpoint": cooling and heating by default; choose Cooling only if your heating is not '
            "electric (e.g. a gas furnace).",
            "TOU changes this setpoint",
            "Choose Cooling only if your heating is not electric (e.g. a gas furnace)",
            "Default: cooling and heating.",
        ),
        _line(
            'If the periods change with the season, set "Only while this is on" to a helper or switch your own '
            "automation turns on, e.g. a peak-season helper.",
            "Only while this is on",
            "input boolean or switch is on (for example a helper that is on only from June to September)",
        ),
        _line(
            f"Optional: {lead['settings'][0]['label']} ({lead['where_to_change'].rsplit(' > ', 1)[-1]}, now "
            f"{zone['current_values']['default_tou_lead_minutes']} minutes), used until it has learned how fast "
            "your house heats and cools.",
            "until enough heat/cool cycles are observed",
            help_for["default_tou_lead_minutes"],
        ),
        _line(
            f"{zone['zone']} has no schedule yet. Details: the TOU Scheduler section of {doc.split('#')[0]}.",
            '"name": "not set"',
            "configuration-options.md#tou-scheduler",
        ),
    ]


def _check(lines: list[dict[str, Any]], calls: list[dict[str, Any]]) -> None:
    """Stop when a reply line leans on something the tool answers no longer say."""
    said = json.dumps([c["result"] for c in calls], ensure_ascii=False)
    for line in lines:
        for fact in line["evidence"]:
            if fact not in said:
                raise SystemExit(
                    f"assistant_demo: the tools no longer say {fact!r}; update the reply in assistant_demo.py"
                )


# ------------------------------------------------------------------------------------------------ the conversation
async def _conversation() -> dict[str, Any]:
    _install_llm_stubs()
    from homeassistant.config_entries import ConfigEntryState  # noqa: PLC0415  (the stubbed one)

    from custom_components.climate_advisor import llm  # noqa: PLC0415  (needs the stubs above)

    hass = _house_hass(lambda **kw: types.SimpleNamespace(**kw), ConfigEntryState.LOADED)
    ctx = _LLMContext(platform="demo", context=None, language="en", assistant="conversation", device_id=None)
    tools = {t.name: t for t in llm.async_get_tools(hass, ctx, llm.API_HOME_ASSISTANT).tools}
    registry = mock.Mock()
    registry.async_get_entity_id.return_value = "binary_sensor.main_floor_blower_would_help_balance"

    async def rooms_payload(hass: Any, coordinator: Any) -> dict[str, Any]:
        return house.ROOMS_PAYLOAD  # the Rooms card's own body (the README's Rooms screenshot)

    async def call(name: str, **args: Any) -> dict[str, Any]:
        with (
            mock.patch.object(llm.translation, "async_get_translations", _translations),
            mock.patch.object(llm.er, "async_get", lambda hass: registry),
            mock.patch.object(llm.ir, "async_get", lambda hass: types.SimpleNamespace(issues={})),
            mock.patch.object(llm.api, "async_rooms_payload", rooms_payload),
            mock.patch.object(llm.api, "_steering_now_inputs", lambda *a: house.STEERING_NOW_INPUTS),
        ):
            out = await tools[name].async_call(hass, _ToolInput(tool_name=name, tool_args=args), ctx)
        if out.error:
            raise SystemExit(f"assistant_demo: {name}({args}) failed: {out.data}")
        return {"tool": name, "args": args, "result": out.data}

    listed = await call("climate_advisor__explain_setting")
    about_calls = [listed]
    plan_calls = [await call("climate_advisor__describe_zone")]
    labels = {s["setting"]: s["label"] for s in listed["result"]["settings"]}
    if "fireplace_entity" not in labels:
        raise SystemExit("assistant_demo: explain_setting no longer lists fireplace_entity")
    fire_calls = [listed, await call("climate_advisor__explain_setting", setting=labels["fireplace_entity"])]
    missing_calls = [await call("climate_advisor__check_setup")]
    rooms_calls = [await call("climate_advisor__describe_zone")]
    tou_calls = [await call("climate_advisor__explain_setting", setting="time of use")]
    turns = []
    for question, calls, reply in (
        (QUESTION_ABOUT, about_calls, _reply_about(about_calls[0]["result"])),
        (QUESTION_PLAN, plan_calls, _reply_plan(plan_calls[0]["result"])),
        (QUESTION_FIREPLACE, fire_calls, _reply_fireplace(fire_calls[1]["result"])),
        (QUESTION_MISSING, missing_calls, _reply_missing(missing_calls[0]["result"])),
        (QUESTION_ROOMS, rooms_calls, _reply_rooms(rooms_calls[0]["result"])),
        (QUESTION_TOU, tou_calls, _reply_tou(tou_calls[0]["result"])),
    ):
        _check(reply, calls)
        turns.append({"question": question, "calls": calls, "reply": reply})
    return {"zone": "Main floor", "turns": turns}


def conversation() -> dict[str, Any]:
    return asyncio.run(_conversation())


def main(out_dir: str) -> None:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    body = conversation()
    (out / "assistant_demo.json").write_text(
        json.dumps(body, default=str, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    print(f"assistant_demo.json in {out}")  # noqa: T201


if __name__ == "__main__":
    main(sys.argv[1])
