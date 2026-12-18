"""The README's assistant demo (docs/screenshots/assistant.gif) only says what Climate Advisor's tools really answer.

tools/docs_screenshots/assistant_demo.py asks the real tools in ``llm.py`` the demo's six questions about the made-up
house and writes the conversation the GIF shows. This runs it into a temporary folder and checks: the six questions in
order, the tools called are Climate Advisor's own (the right one for each question), every number in a reply is in the
tools' answers, every fact a reply line names is in them, the replies are short, and the README shows the GIF in its
own section above "What it does", without repeating the questions. The time-of-use answer names no utility hours or
prices: Climate Advisor does not know them, so it only says where to enter them.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "tools" / "docs_screenshots" / "assistant_demo.py"
QUESTIONS = [
    "What does Climate Advisor do?",
    "What's my Climate Advisor plan for today?",
    "How do I configure a fireplace in Climate Advisor?",
    "What have I not configured in Climate Advisor?",
    "What does room steering report, and should I adjust any registers?",
    # the owner's own wording, kept as typed
    "can you help me build an automation integration to work with PG&E and my TOU-B power plan in San Francisco, CA?",
]
# the tool each question is answered from
ANSWERED_BY = [
    "climate_advisor__explain_setting",
    "climate_advisor__describe_zone",
    "climate_advisor__explain_setting",
    "climate_advisor__check_setup",
    "climate_advisor__describe_zone",
    "climate_advisor__explain_setting",
]
# the longest reply each question may have; the last one (time-of-use) is long and scrolls in the GIF
MOST_LINES = [6, 6, 6, 6, 6, 8]
TOOLS = {"climate_advisor__describe_zone", "climate_advisor__explain_setting", "climate_advisor__check_setup"}
NUMBER = re.compile(r"\d+(?:\.\d+)?")


def _numbers(node: object, out: set[float]) -> set[float]:
    """Every number in a JSON answer: number values and numbers written inside its text."""
    if isinstance(node, dict):
        for v in node.values():
            _numbers(v, out)
    elif isinstance(node, list):
        for v in node:
            _numbers(v, out)
    elif isinstance(node, bool):
        pass
    elif isinstance(node, (int, float)):
        out.add(float(node))
    elif isinstance(node, str):
        out.update(float(n) for n in NUMBER.findall(node))
    return out


def test_the_demo_replies_use_only_what_the_tools_answered(tmp_path: Path) -> None:
    run = subprocess.run(
        [sys.executable, str(SCRIPT), str(tmp_path)], cwd=REPO, capture_output=True, text=True, timeout=60, check=False
    )
    assert run.returncode == 0, run.stderr
    demo = json.loads((tmp_path / "assistant_demo.json").read_text(encoding="utf-8"))

    assert demo["zone"] == "Main floor"
    assert [t["question"] for t in demo["turns"]] == QUESTIONS
    for turn, tool, most in zip(demo["turns"], ANSWERED_BY, MOST_LINES, strict=True):
        assert turn["calls"], f"{turn['question']}: no tool was asked"
        assert {c["tool"] for c in turn["calls"]} <= TOOLS
        assert turn["calls"][-1]["tool"] == tool, f"{turn['question']}: not answered from {tool}"
        said = json.dumps([c["result"] for c in turn["calls"]], ensure_ascii=False)
        known = set()
        for call in turn["calls"]:
            _numbers(call["result"], known)
        assert 3 <= len(turn["reply"]) <= most, f"{turn['question']}: the reply is not short"
        for line in turn["reply"]:
            for n in NUMBER.findall(line["text"]):
                assert float(n) in known, f"{line['text']!r}: {n} is not in the tools' answers"
            for fact in line["evidence"]:
                assert fact in said, f"{line['text']!r}: the tools do not say {fact!r}"

    about, plan, _fire, missing, rooms, tou = (turn["calls"][-1]["result"] for turn in demo["turns"])
    assert about["about"], "the overview comes from explain_setting's own words"
    plan = plan["zones"][0]
    assert plan["zone"] == "Main floor" and plan["running"] is True
    assert missing["zones"][0]["features_not_set_up"], "the made-up house leaves some features out"
    assert missing["zones"][0]["problems"], "and has one setup problem to fix"
    advice = rooms["zones"][0]["register_advice"]["rooms"]
    assert rooms["zones"][0]["steering"]["who_steers"] == "rooms"
    assert any(a.get("change_first") for a in advice) and any(not a.get("change_first") for a in advice)
    # the time-of-use question is answered from the feature's setup guide, not from guesses about the utility
    assert demo["turns"][-1]["calls"][-1]["args"] == {"setting": "time of use"}
    assert tou["feature"] == "time_of_use"
    tou_reply = " ".join(line["text"] for line in demo["turns"][-1]["reply"])
    assert "high-rate periods" in tou_reply and "TOU Scheduler" in tou_reply and "Only while this is on" in tou_reply
    clock = re.compile(r"\b\d{1,2}(?::\d\d)?\s*(?:am|pm|AM|PM)\b|\$|¢|cents|kWh")
    assert not clock.search(tou_reply), "the reply must not state the utility's hours or prices"


def test_the_readme_shows_the_demo_above_what_it_does() -> None:
    readme = (REPO / "README.md").read_text(encoding="utf-8")
    section = readme.index("\n## Ask Home Assistant's assistant\n")
    assert section < readme.index("\n## What it does\n"), "the assistant section comes before What it does"
    body = readme[section : readme.index("\n## What it does\n")]
    assert "(docs/screenshots/assistant.gif)" in body
    for question in QUESTIONS:
        # owner: the GIF shows the questions; a list beside it reads as the only questions it answers
        assert question not in body, f"the README lists the demo question {question!r} again"
    assert readme.count("(docs/screenshots/assistant.gif)") == 1
    assert (REPO / "docs" / "screenshots" / "assistant.gif").read_bytes()[:6] == b"GIF89a"
