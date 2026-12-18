"""The README's assistant demo (docs/screenshots/assistant.gif) only says what Climate Advisor's tools really answer.

tools/docs_screenshots/assistant_demo.py asks the real tools in ``llm.py`` the demo's two questions about the made-up
house and writes the conversation the GIF shows. This runs it into a temporary folder and checks: the two questions,
the tools called are Climate Advisor's own, every number in a reply is in the tools' answers, every fact a reply line
names is in them, the replies are short, and the README shows the GIF.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "tools" / "docs_screenshots" / "assistant_demo.py"
QUESTIONS = ["What's my Climate Advisor plan for today?", "How do I configure a fireplace in Climate Advisor?"]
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
    for turn in demo["turns"]:
        assert turn["calls"], f"{turn['question']}: no tool was asked"
        assert {c["tool"] for c in turn["calls"]} <= TOOLS
        said = json.dumps([c["result"] for c in turn["calls"]], ensure_ascii=False)
        known = set()
        for call in turn["calls"]:
            _numbers(call["result"], known)
        assert 3 <= len(turn["reply"]) <= 6, f"{turn['question']}: the reply is not short"
        for line in turn["reply"]:
            for n in NUMBER.findall(line["text"]):
                assert float(n) in known, f"{line['text']!r}: {n} is not in the tools' answers"
            for fact in line["evidence"]:
                assert fact in said, f"{line['text']!r}: the tools do not say {fact!r}"

    plan = demo["turns"][0]["calls"][0]["result"]["zones"][0]
    assert plan["zone"] == "Main floor" and plan["running"] is True


def test_the_readme_shows_the_demo() -> None:
    readme = (REPO / "README.md").read_text(encoding="utf-8")
    assert "(docs/screenshots/assistant.gif)" in readme
    assert (REPO / "docs" / "screenshots" / "assistant.gif").read_bytes()[:6] == b"GIF89a"
