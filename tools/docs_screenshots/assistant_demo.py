"""The README's assistant demo (docs/screenshots/assistant.gif): two questions to Home Assistant's assistant, answered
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

QUESTION_PLAN = "What's my Climate Advisor plan for today?"
QUESTION_FIREPLACE = "How do I configure a fireplace in Climate Advisor?"
CLIMATE = "climate.thermostat"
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
    engine = types.SimpleNamespace(is_paused_by_door=False, _manual_override_active=False, _grace_active=False)
    coordinator = types.SimpleNamespace(
        data=data,
        _automation_enabled=True,
        automation_engine=engine,
        current_hold_payload=lambda: None,
        blower_balance_view=_blower_view,
    )
    entry = types.SimpleNamespace(
        entry_id=house.ZONE,
        title="Main floor",
        data={"climate_entity": CLIMATE, "weather_entity": "weather.home", "temp_unit": house.UNIT},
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
        },
    )
    return types.SimpleNamespace(
        config_entries=types.SimpleNamespace(async_entries=lambda domain: [entry]),
        states=types.SimpleNamespace(get=lambda entity_id: thermostat if entity_id == CLIMATE else None),
        config=types.SimpleNamespace(language="en", units=types.SimpleNamespace(temperature_unit="°F")),
    )


# ------------------------------------------------------------------------------------------------ the replies
def _t(value: float) -> str:
    return f"{value:g}°F"


def _line(text: str, *evidence: str) -> dict[str, Any]:
    return {"text": text, "evidence": list(evidence)}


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

    async def call(name: str, **args: Any) -> dict[str, Any]:
        with (
            mock.patch.object(llm.translation, "async_get_translations", _translations),
            mock.patch.object(llm.er, "async_get", lambda hass: registry),
        ):
            out = await tools[name].async_call(hass, _ToolInput(tool_name=name, tool_args=args), ctx)
        if out.error:
            raise SystemExit(f"assistant_demo: {name}({args}) failed: {out.data}")
        return {"tool": name, "args": args, "result": out.data}

    plan_calls = [await call("climate_advisor__describe_zone")]
    listed = await call("climate_advisor__explain_setting")
    labels = {s["setting"]: s["label"] for s in listed["result"]["settings"]}
    if "fireplace_entity" not in labels:
        raise SystemExit("assistant_demo: explain_setting no longer lists fireplace_entity")
    fire_calls = [listed, await call("climate_advisor__explain_setting", setting=labels["fireplace_entity"])]
    plan = _reply_plan(plan_calls[0]["result"])
    fire = _reply_fireplace(fire_calls[1]["result"])
    _check(plan, plan_calls)
    _check(fire, fire_calls)
    return {
        "zone": "Main floor",
        "turns": [
            {"question": QUESTION_PLAN, "calls": plan_calls, "reply": plan},
            {"question": QUESTION_FIREPLACE, "calls": fire_calls, "reply": fire},
        ],
    }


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
