"""Issue #1625: a workflow's Claude step says why it could not run, without exposing the transcript or a token."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parent.parent / ".github" / "scripts" / "autodiag_failure.py"
_spec = importlib.util.spec_from_file_location("autodiag_failure", _SCRIPT)
autodiag = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(autodiag)


def _result(**fields):
    return {"type": "result", "subtype": "success", "is_error": True, "num_turns": 1, "total_cost_usd": 0, **fields}


@pytest.mark.parametrize(
    ("text", "subtype", "kind"),
    [
        ("Invalid API key · Please run /login", "success", "authentication"),
        ("OAuth token has expired", "success", "authentication"),
        ("Claude AI usage limit reached|1763600000", "success", "usage limit"),
        ("API Error: 529 Overloaded", "success", "API unavailable"),
        ("Credit balance is too low", "success", "out of credit"),  # Issue #1764 (seen 2026-11-29)
        ("", "error_max_turns", "turn limit"),
        ("something nobody anticipated", "success", "unknown"),
    ],
)
def test_each_failure_kind_is_named(text, subtype, kind):
    info = autodiag.summarize([{"type": "system"}, _result(result=text, subtype=subtype)])
    assert info["kind"] == kind


def test_the_json_array_and_the_one_message_per_line_forms_both_read(tmp_path):
    msgs = [{"type": "system", "subtype": "init"}, _result(result="Invalid API key · Please run /login")]
    array = tmp_path / "a.json"
    array.write_text(json.dumps(msgs), encoding="utf-8")
    ndjson = tmp_path / "b.json"
    ndjson.write_text("\n".join(json.dumps(m) for m in msgs), encoding="utf-8")
    assert autodiag.load_messages(array) == autodiag.load_messages(ndjson) == msgs


def test_token_like_text_never_reaches_the_summary_or_the_comment():
    leak = "boom sk-ant-oat01-EXAMPLEFAKEEXAMPLEFAKEEXAMPLEFAKE0000000000 and " + "x" * 50
    info = autodiag.summarize([_result(result=leak)])
    assert "sk-ant" not in info["message"] and "x" * 40 not in info["message"]
    assert info["message"].count("[redacted]") == 2


def test_only_the_last_result_message_is_used_never_the_transcript():
    msgs = [
        {"type": "assistant", "message": {"content": "private transcript text"}},
        _result(result="first try"),
        _result(result="Invalid API key · Please run /login"),
    ]
    info = autodiag.summarize(msgs)
    assert info["message"] == "Invalid API key · Please run /login"
    assert "transcript" not in json.dumps(info)


def test_a_missing_execution_file_still_reports_and_comments(tmp_path, monkeypatch, capsys):
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("EXEC_FILE", str(tmp_path / "nope.json"))
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setenv("RUN_URL", "https://example/run/1")
    autodiag.main()
    out = capsys.readouterr().out
    assert "could not run (unknown)" in out and "https://example/run/1" in out
    assert "(no error text in the execution file)" in summary.read_text(encoding="utf-8")


def test_the_real_20_november_failure_shape_reads_as_unknown_without_text(tmp_path, monkeypatch, capsys):
    """Run 44774348320: a result with is_error and no text at all (the action had hidden it) -- the comment still
    explains the next step instead of saying nothing."""
    exec_file = tmp_path / "claude-execution-output.json"
    exec_file.write_text(json.dumps([{"type": "system", "subtype": "init"}, _result()]), encoding="utf-8")
    monkeypatch.setenv("EXEC_FILE", str(exec_file))
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    autodiag.main()
    assert "re-run the job in debug mode" in capsys.readouterr().out


def test_the_posted_text_cannot_carry_a_nightly_run_marker_or_any_html_comment_1760(tmp_path, monkeypatch, capsys):
    """The comment is posted as github-actions[bot], which is trusted text: the agent's words must not
    be able to plant a `<!-- nightly-run: N -->` there."""
    marker = "<!-- nightly-run: 12345 -->"
    info = autodiag.summarize([_result(result=f"boom {marker} <!-- x --> <script>")])
    assert "<" not in info["message"] and "nightly-run: 12345" in info["message"]
    f = tmp_path / "exec.json"
    f.write_text(json.dumps([_result(result=f"boom {marker}")]))
    monkeypatch.setenv("EXEC_FILE", str(f))
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    autodiag.main()
    assert "<!--" not in capsys.readouterr().out


# Issue #1764: the refused tool calls are listed (name + short redacted input), never their output or the transcript.
# B7: the agent's / the log's text goes inside an inline code span of a public comment. It must not be able to close
# the span (then links, images and Markdown render) or mention a user.
_BREAKOUT = (
    "boom ``` ` `` ` then [click](https://evil.example/x) ![i](https://evil.example/p.png) cc @octocat @org/team"
)


def _only_code_span_line(text: str, prefix: str) -> str:
    return next(line for line in text.splitlines() if line.startswith(prefix))


def test_a_backtick_in_the_agent_text_cannot_close_the_code_span_nor_mention_anyone(tmp_path, monkeypatch, capsys):
    f = tmp_path / "exec.json"
    f.write_text(json.dumps([_result(result=_BREAKOUT)]), encoding="utf-8")
    monkeypatch.setenv("EXEC_FILE", str(f))
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    autodiag.main()
    line = _only_code_span_line(capsys.readouterr().out, "- Error: ")
    # exactly the opening and the closing backtick that the comment template itself writes
    assert line.count("`") == 2 and line.startswith("- Error: `") and line.endswith("`")
    # every @ is followed by a zero-width space, so GitHub sees no mention
    assert "@octocat" not in line and "@org/team" not in line and line.count("@") == line.count("@​") == 2


def test_the_same_holds_for_the_job_summary(tmp_path, monkeypatch):
    f = tmp_path / "exec.json"
    summary = tmp_path / "summary.md"
    f.write_text(
        json.dumps([_result(result=_BREAKOUT)]),
        encoding="utf-8",
    )
    monkeypatch.setenv("EXEC_FILE", str(f))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    autodiag.main()
    err = _only_code_span_line(summary.read_text(encoding="utf-8"), "- Error: ")
    assert err.count("`") == 2 and "@octocat" not in err
    assert autodiag.redact("a`b@c") == "a'b@​c"
