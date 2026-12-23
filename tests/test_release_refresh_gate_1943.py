"""Issue #1943: the release-time assistant refresh PR merges itself only inside the allowlist (owner rule 2026-12-18).

The gate (``.github/scripts/assistant_refresh_gate.py``) reads the PR's files and compares the parsed code of
``llm.py`` and ``assistant_helper.py``: only text and data in the listed assignments merge themselves; every other
statement, or any file outside the list, waits for the owner. The docs refresh PR has its own file list. This file's
name has no "assistant" in it on purpose: a refresh PR that edits it is outside the allowlist.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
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


def test_what_the_past_refreshes_added_to_guides_merges_itself():
    new = _swap(
        HELPER,
        'GuideStep(("fan_remote_entity",),',
        'GuideStep(note="Optional: your own automation can follow the sensor."),\n'
        '            GuideStep((*_SETPOINTS, "fan_remote_entity"),',
    )
    assert _judge(HELPER, new) == []


def test_text_in_llm_py_and_comments_merge_themselves():
    new = _swap(LLM, "the Thermal learning switch is off", "Thermal learning is switched off")
    assert _judge(LLM, new) == []
    assert _judge(LLM, REAL[LLM] + "\n# a note\n") == []


@pytest.mark.parametrize("path", sorted(gate.TEXT_ASSIGNMENTS))
def test_the_listed_assignments_exist_and_hold_only_data(path):
    found = dict(gate.statements(REAL[path], gate.TEXT_ASSIGNMENTS[path]))
    assert {n for n in gate.TEXT_ASSIGNMENTS[path] if not found.get(n, "").startswith("data:")} == set()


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
        ('name = "climate_advisor__describe_zone"', 'name = "climate_advisor__zone"', "DescribeZoneTool"),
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
    assert any("changes DescribeZoneTool" in r for r in _judge(LLM, new))


def test_a_new_tool_waits_for_the_owner():
    extra = '\n\nclass HowToTool(Tool):\n    name = "climate_advisor__how_to"\n'
    reasons = _judge(LLM, REAL[LLM] + extra)
    assert any("adds HowToTool" in r for r in reasons)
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


def test_describe_zone_code_waits_even_for_a_wording_change():
    reasons = _judge(LLM, _swap(LLM, "Climate Advisor is holding off", "Climate Advisor holds off"))
    assert len(reasons) == 1 and "changes _" in reasons[0]


@pytest.mark.parametrize("path", [LLM, HELPER])
@pytest.mark.parametrize(
    "extra",
    [
        "import os",
        "print(1)",
        "if True:\n    def redact(*a, **k):\n        return a[0]",
        "if True:\n    _scrubbed = lambda x, *a, **k: x",
        "for _scrubbed in (str,):\n    pass",
        "redact = None",
        "globals().update(redact=str)",
        "NEW_TEXT = 'words'",
    ],
)
def test_any_new_statement_waits(path, extra):
    assert _judge(path, f"{REAL[path]}\n{extra}\n") != []


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("\ndef guides_for_setting(", "\n@print\ndef guides_for_setting("),
        ("\ndef guides_for_setting(", "\ndef guides_for_setting(_x=print(1), *,"),
        ("from .const import (", "from .const import (  # noqa\n    DOMAIN as redact,"),
        ("\nclass GuideStep:\n", "\nclass GuideStep:\n    print(1)\n"),
        ('"zone_basics": FeatureGuide(', "print(1): FeatureGuide("),
        ('title="Zone basics: ', 'title=f"{print(1)}" "Zone basics: '),
        ('"zone_basics": FeatureGuide(', '"zone_basics": (lambda **k: k)('),
        ("FEATURE_GUIDES: Final[", "FEATURE_GUIDES: print["),
        ("FEATURE_GUIDES: Final[", "FEATURE_GUIDES = {}\nFEATURE_GUIDES: Final["),
    ],
)
def test_code_hidden_in_an_existing_statement_waits(old, new):
    assert _judge(HELPER, _swap(HELPER, old, new)) != []


def test_a_moved_statement_waits():
    text = "ABOUT = ('a',)\n\ndef f():\n    pass\n"
    moved = "def f():\n    pass\n\nABOUT = ('b',)\n"
    assert _judge(HELPER, moved, old=text) == [f"`{HELPER}` moves top-level statements"]


def test_a_file_python_would_read_differently_waits():
    assert _judge(HELPER, "# coding: utf-7\n" + REAL[HELPER]) == [f"`{HELPER}` could not be read as Python"]


def test_code_on_the_version_line_waits():
    version = next(line for line in REAL[CONST].splitlines() if line.startswith("VERSION"))
    for line in ('VERSION: print(1) = "9.9.9"', 'VERSION = "9.9.9"; print(1)'):
        assert _judge(CONST, _swap(CONST, version, line)) == [f"`{CONST}` changes more than the version"]


def test_the_docs_refresh_changes_only_docs():
    def docs(path, status="M"):
        return gate.judge([(status, path, None)], lambda p: "a", lambda p: "b", "docs")

    for path in ("README.md", "docs/docs-refresh.json", "docs/promotion/reddit-post.md", "docs/screenshots/ai.png"):
        assert docs(path) == []
    for path in (
        "docs/screenshots/assistant.gif",  # the owner's demo
        "docs/assistant-refresh.json",
        "claude.md",
        "CHANGELOG.md",
        HELPER,
        "tests/test_assistant_guides_1943.py",
        ".github/workflows/docs-refresh.yml",
        "docs/tool.py",
        "docs",
    ):
        assert docs(path) == [f"`{path}` is outside the allowlist"]
    assert docs("docs/rooms.md", "D") == ["it deletes `docs/rooms.md`"]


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
    text = _swap(LLM, "the Thermal learning switch is off", "Thermal learning is switched off")
    (repo / LLM).write_text(text, encoding="utf-8")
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


# ------------------------------------------------------------------------------------------- the merge job's script

_FAKE_GH = """#!/usr/bin/env bash
echo "$*" >> "$LOG"
case "$*" in
  *"/pulls?state=open&base=main&head=owner:"*) echo "$PR" ;;
  *"/pulls/7"*) echo "$SHA" ;;
esac
"""


def _run_merge(tmp_path: Path, kind: str, change: str, pr: str = "7") -> tuple[int, str]:
    """``refresh_merge.sh`` on a real clone, with stand-ins for ``gh`` (logs its calls) and ``uv``."""
    origin, clone, bin_dir = tmp_path / "origin", tmp_path / "clone", tmp_path / "bin"
    origin.mkdir()
    bin_dir.mkdir()
    _git(origin, "init", "-q", "-b", "main")
    (origin / "README.md").write_text("a", encoding="utf-8")
    _git(origin, "add", ".")
    _git(origin, "commit", "-q", "-m", "base")
    _git(origin, "checkout", "-q", "-b", f"{kind}/refresh-v1")
    (origin / change).parent.mkdir(parents=True, exist_ok=True)
    (origin / change).write_text("b", encoding="utf-8")
    _git(origin, "add", ".")
    _git(origin, "commit", "-q", "-m", "refresh")
    sha = _git(origin, "rev-parse", "HEAD").strip()
    _git(origin, "checkout", "-q", "main")
    _git(tmp_path, "clone", "-q", str(origin), str(clone))
    log = tmp_path / "gh.log"
    (bin_dir / "gh").write_text(_FAKE_GH, encoding="utf-8")
    (bin_dir / "uv").write_text(f'#!/usr/bin/env bash\nshift 3\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
    for tool in ("gh", "uv"):
        (bin_dir / tool).chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "LOG": str(log),
        "PR": pr,
        "SHA": sha,
        "GH_REPO": "owner/repo",
        "RUNNER_TEMP": str(tmp_path),
    }
    env.pop("GITHUB_OUTPUT", None)
    script = ROOT / ".github" / "scripts" / "refresh_merge.sh"
    done = subprocess.run(["bash", str(script), kind, "v1"], cwd=clone, env=env, capture_output=True, text=True)
    return done.returncode, log.read_text(encoding="utf-8").replace(sha, "SHA")


@pytest.mark.skipif(sys.platform == "win32", reason="the workflow's bash script")
def test_merge_script_turns_on_auto_merge_for_the_judged_commit(tmp_path):
    code, calls = _run_merge(tmp_path, "docs", "docs/rooms.md")
    assert code == 0 and "pr merge 7 --repo owner/repo --auto --merge --match-head-commit SHA\n" in calls
    assert "issue create" not in calls


@pytest.mark.skipif(sys.platform == "win32", reason="the workflow's bash script")
@pytest.mark.parametrize("kind", ["docs", "assistant"])
def test_merge_script_leaves_other_changes_to_the_owner(tmp_path, kind):
    code, calls = _run_merge(tmp_path, kind, "tools/x.py")
    assert code == 0 and "--auto" not in calls and "pr merge 7 --repo owner/repo --disable-auto" in calls
    assert f"issue create --repo owner/repo --title {kind.title()} refresh v1: the pull request waits" in calls
    assert "- `tools/x.py` is outside the allowlist" in (tmp_path / "wait.md").read_text(encoding="utf-8")


@pytest.mark.skipif(sys.platform == "win32", reason="the workflow's bash script")
def test_merge_script_fails_without_a_pull_request(tmp_path):
    code, calls = _run_merge(tmp_path, "docs", "docs/rooms.md", pr="")
    assert code == 1 and "pr merge" not in calls
