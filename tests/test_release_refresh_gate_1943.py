"""Issue #1943: the release-time assistant refresh PR merges itself only inside the allowlist (owner rule 2026-12-18).

The gate (``.github/scripts/assistant_refresh_gate.py``) reads the PR's files and compares the parsed code of
``llm.py`` and ``assistant_helper.py``: text fixes merge themselves; a new or renamed tool, a changed AI option, prompt,
``async_get_tools`` or redaction, or any file outside the list waits for the owner. This file's name has no
"assistant" in it on purpose: a refresh PR that edits it is outside the allowlist.
"""

from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
_SCRIPT = ROOT / ".github" / "scripts" / "assistant_refresh_gate.py"
_spec = importlib.util.spec_from_file_location("assistant_refresh_gate", _SCRIPT)
gate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gate)

PKG = "custom_components/climate_advisor"
LLM = f"{PKG}/llm.py"
HELPER = f"{PKG}/assistant_helper.py"
CONST = f"{PKG}/const.py"
MANIFEST = f"{PKG}/manifest.json"
REAL = {path: (ROOT / path).read_text(encoding="utf-8") for path in (LLM, HELPER, CONST, MANIFEST)}


def _judge(path: str, new: str, old: str | None = None, status: str = "M") -> list[str]:
    before = {path: REAL.get(path, "") if old is None else old}
    return gate.judge([(status, path, None)], before.get, {path: new}.get)


def _swap(path: str, old: str, new: str) -> str:
    text = REAL[path]
    assert text.count(old) == 1, old
    return text.replace(old, new)


# ------------------------------------------------------------------------------------------------ allowed: text fixes


def test_a_guide_summary_fix_merges_itself():
    new = _swap(HELPER, 'title="Zone basics: thermostat', 'title="Zone basics:  thermostat')
    assert _judge(HELPER, new) == []


def test_a_describe_zone_wording_fix_and_a_tool_description_fix_merge_themselves():
    new = _swap(LLM, "Climate Advisor is holding off", "Climate Advisor holds off")
    new = new.replace("zone is doing now and why: its status", "zone does now and why: its status")
    assert _judge(LLM, new) == []


@pytest.mark.parametrize(
    "path",
    [
        "docs/assistant-helper.md",
        "docs/assistant-refresh.json",
        "CHANGELOG.md",
        f"{PKG}/fix_history.jsonl",
        "tests/test_assistant_guides_1943.py",
        "tests_ha/test_assistant_describe_1943.py",
        "tests/sub/fixture_assistant.json",
    ],
)
def test_allowlisted_files(path):
    assert gate.judge([("A", path, None)], lambda p: None, lambda p: "x") == []


def test_only_the_version_changes_in_const_and_manifest():
    version = next(line for line in REAL[CONST].splitlines() if line.startswith("VERSION"))
    assert _judge(CONST, _swap(CONST, version, 'VERSION = "9.9.9"')) == []
    manifest = REAL[MANIFEST].replace('"version":', '"version": "9.9.9", "old_version":', 1)
    assert _judge(MANIFEST, manifest) != []  # a second key is more than the version
    import json

    data = json.loads(REAL[MANIFEST])
    data["version"] = "9.9.9"
    assert _judge(MANIFEST, json.dumps(data, indent=2)) == []


# ------------------------------------------------------------------------------------------------ waits for the owner


@pytest.mark.parametrize(
    ("old", "new", "what"),
    [
        ('name = "climate_advisor__describe_zone"', 'name = "climate_advisor__zone"', "DescribeZoneTool.name"),
        ('API_ASSIST = "assist"', 'API_ASSIST = "assist2"', "API_ASSIST"),
        ("When asked what Climate Advisor does, call", "When asked what it does, call", "PROMPT_ADMIN"),  # mid-text
        ("prompt=PROMPT_ASSIST)", "prompt=PROMPT_ADMIN)", "async_get_tools"),
        (
            "tools=[CheckSetupTool(), ExplainSettingTool(), DescribeZoneTool(api_id)]",
            "tools=[CheckSetupTool(), DescribeZoneTool(api_id)]",
            "async_get_tools",
        ),
        ("ah.secret_strings(entry.options)", "ah.secret_strings(entry.data)", "_scrubbed"),
    ],
)
def test_one_way_doors_in_llm_py_wait_for_the_owner(old, new, what):
    reasons = _judge(LLM, _swap(LLM, old, new))
    assert any(what in r for r in reasons), reasons


def test_a_changed_tool_answer_waits_for_the_owner():
    new = _swap(
        LLM, 'return ToolResult(data=_scrubbed(hass, {"zones": zones}))', 'return ToolResult(data={"zones": zones})'
    )
    assert any("DescribeZoneTool.async_call" in r for r in _judge(LLM, new))


def test_a_new_tool_waits_for_the_owner():
    extra = '\n\nclass HowToTool(Tool):\n    name = "climate_advisor__how_to"\n'
    reasons = _judge(LLM, REAL[LLM] + extra)
    assert any("adds tool class HowToTool" in r for r in reasons)
    assert any("climate_advisor__* names" in r for r in reasons)
    # a new tool name anywhere, even outside a Tool class
    assert any("names" in r for r in _judge(HELPER, REAL[HELPER] + '\nX = "climate_advisor__how_to"\n'))


def test_a_weaker_secret_list_waits_for_the_owner():
    new = _swap(HELPER, '"password", "passwd"', '"passwd"')
    assert any("SECRET_KEY_PARTS" in r for r in _judge(HELPER, new))


@pytest.mark.parametrize("name", ["scrub", "is_secret_setting", "shown_value", "redact", "secret_strings"])
def test_redaction_in_assistant_helper_waits_for_the_owner(name):
    text = REAL[HELPER]
    start = text.index(f"\ndef {name}(")
    end = text.index("\n\n\n", start)  # the end of the function
    new = text[:end] + "\n    return None" + text[end:]
    assert any(f"changes {name}" in r for r in _judge(HELPER, new)), name


@pytest.mark.parametrize(
    "path",
    [
        ".github/scripts/assistant_refresh_gate.py",
        ".github/workflows/docs-refresh.yml",
        "tests/test_release_refresh_gate_1943.py",  # this file: no "assistant" in its name
        "tools/assistant_coverage.py",  # "assistant" in the name, but not a test
        f"{PKG}/coordinator.py",
        "README.md",
        "claude.md",
    ],
)
def test_files_outside_the_allowlist_wait(path):
    assert gate.judge([("M", path, None)], lambda p: "a", lambda p: "b") == [f"`{path}` is outside the allowlist"]


def test_const_change_beyond_the_version_waits():
    new = _swap(CONST, 'VERSION = "', 'EXTRA = 1\nVERSION = "')
    assert _judge(CONST, new) == [f"`{CONST}` changes more than the version"]


def test_deletes_renames_and_unreadable_code_wait():
    assert gate.judge([("D", "docs/assistant-helper.md", None)], dict().get, dict().get) == [
        "it deletes `docs/assistant-helper.md`"
    ]
    renamed = gate.judge([("R", "tests/test_assistant_b.py", "tests/test_assistant_a.py")], dict().get, dict().get)
    assert renamed == ["it renames `tests/test_assistant_a.py` to `tests/test_assistant_b.py`"]
    assert _judge(LLM, "def broken(:\n") == [f"`{LLM}` could not be read as Python"]


def test_parse_name_status():
    text = "M\tCHANGELOG.md\nR087\ttests/a_assistant.py\ttests/b_assistant.py\nA\tdocs/assistant-refresh.json\n"
    assert gate.parse_name_status(text) == [
        ("M", "CHANGELOG.md", None),
        ("R", "tests/b_assistant.py", "tests/a_assistant.py"),
        ("A", "docs/assistant-refresh.json", None),
    ]


# ------------------------------------------------------------------------------------------------ end to end on git


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def test_main_on_a_real_git_history(tmp_path, monkeypatch, capsys):
    repo = tmp_path / "repo"
    (repo / PKG).mkdir(parents=True)
    (repo / LLM).write_text(REAL[LLM], encoding="utf-8")
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "checkout", "-q", "-b", "assistant/refresh-v1")
    (repo / LLM).write_text(_swap(LLM, "Climate Advisor is holding off", "Climate Advisor holds off"), encoding="utf-8")
    (repo / "docs").mkdir()
    (repo / "docs" / "assistant-refresh.json").write_text('{"covered_release": "v1"}', encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "fix")
    monkeypatch.chdir(repo)
    out, why = tmp_path / "out.txt", tmp_path / "why.md"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    assert gate.main(["--base", "main", "--head", "assistant/refresh-v1", "--reasons-file", str(why)]) == 0
    assert out.read_text(encoding="utf-8") == "allowed=true\n" and why.read_text(encoding="utf-8") == ""

    (repo / "README.md").write_text("x", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "more")
    gate.main(["--base", "main", "--head", "assistant/refresh-v1", "--reasons-file", str(why)])
    assert out.read_text(encoding="utf-8").endswith("allowed=false\n")
    assert why.read_text(encoding="utf-8") == "- `README.md` is outside the allowlist\n"
    assert "allowed=false" in capsys.readouterr().out
