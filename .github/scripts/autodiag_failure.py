"""Issue #1625: say why a workflow's Claude step could not run.

The Claude action hides Claude's output (this repo is public), so a failed run only said "is_error:true". This script
reads the action's execution file and takes out JUST the final error message -- never the transcript -- redacts
anything token-like, names the kind of failure and what to do, appends that to the job summary, and prints the
comment on stdout.

It always exits 0.

Inputs (environment): EXEC_FILE (the action's ``execution_file`` output; falls back to
``$RUNNER_TEMP/claude-execution-output.json``), ISSUE, RUN_URL, GITHUB_STEP_SUMMARY. Standard library only.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

_TOKEN_LIKE = re.compile(r"sk-ant-[A-Za-z0-9_-]+|[A-Za-z0-9_-]{40,}")

# (kind, words that identify it in the error text or result subtype, what the owner should do)
_KINDS = (
    (
        "authentication",
        ("invalid api key", "/login", "oauth", "unauthorized", "401", "authentication", "expired", "revoked"),
        "The Anthropic workload identity federation login was refused. Check in the Claude Console that the "
        "federation rule, service account and workspace named in the workflow still exist and that the rule allows "
        "this repository, workflow and event, then re-run the job.",
    ),
    (
        "out of credit",
        ("credit balance",),
        "The Anthropic organization behind the workload identity federation rule is out of credit. Add credit in the "
        "Claude Console (Billing) for that organization, then re-run the job.",
    ),
    (
        "usage limit",
        ("usage limit", "rate limit", "429", "limit reached", "hit your"),
        "The Claude subscription behind the token hit its usage limit. Re-run the job after the limit resets.",
    ),
    (
        "API unavailable",
        ("overloaded", "529", "service unavailable", "503"),
        "The Claude API was overloaded or unavailable. Re-run the job later.",
    ),
    (
        "turn limit",
        ("max_turns", "max turns"),
        "It used all its turns without finishing. Read the run, then re-run the job.",
    ),
)
_UNKNOWN_TODO = "Read the run log; if it says nothing more, re-run the job in debug mode."


def load_messages(path: Path) -> list[dict]:
    """The execution file as a list of messages: one JSON array, or one JSON message per line."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return []
    try:
        data = json.loads(text)
        items = data if isinstance(data, list) else [data]
    except json.JSONDecodeError:
        items = []
        for line in text.splitlines():
            try:
                items.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return [m for m in items if isinstance(m, dict)]


def redact(text: str, limit: int = 400) -> str:
    # Issue #1760: this text can be posted as github-actions[bot]. "<" is
    # escaped so the agent's own words cannot carry a "<!-- nightly-run: N -->" marker (or any HTML comment) into
    # trusted text.
    #
    # B7: the result is written inside an inline code span (`...`) of a comment, and the agent's / the log's text is
    # untrusted. A backtick would close the span and let the rest render as Markdown (links, images), and an "@name"
    # would mention that user. Backticks become apostrophes (no code span can be closed or opened), and "@" gets a
    # zero-width space after it, so GitHub finds no mention (the text still reads the same).
    safe = text.replace("<", "&lt;").replace("`", "'").replace("@", "@\u200b")
    return " ".join(_TOKEN_LIKE.sub("[redacted]", safe).split())[:limit]


def summarize(messages: list[dict]) -> dict[str, str]:
    """kind, error message (redacted), result subtype, turns and cost of the last result message."""
    result = next((m for m in reversed(messages) if m.get("type") == "result"), {})
    raw = result.get("result") or result.get("error") or ""
    if not raw:
        raw = next((m["error"] for m in reversed(messages) if m.get("error")), "")
    msg = redact(str(raw)) or "(no error text in the execution file)"
    subtype = str(result.get("subtype", ""))
    hay = f"{msg} {subtype}".lower()
    kind, todo = "unknown", _UNKNOWN_TODO
    for name, words, what in _KINDS:
        if any(w in hay for w in words):
            kind, todo = name, what
            break
    return {
        "kind": kind,
        "message": msg,
        "subtype": subtype or "?",
        "turns": str(result.get("num_turns", "?")),
        "cost": str(result.get("total_cost_usd", "?")),
        "todo": todo,
    }


def _exec_path() -> Path:
    path = Path(os.environ.get("EXEC_FILE") or "")
    if not path.is_file():
        path = Path(os.environ.get("RUNNER_TEMP", ".")) / "claude-execution-output.json"
    return path


def main() -> None:
    info = summarize(load_messages(_exec_path()))
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as fh:
            fh.write(
                f"### Claude could not run: {info['kind']}\n\n"
                f"- Error: `{info['message']}`\n"
                f"- Result subtype: `{info['subtype']}`, turns: {info['turns']}, cost: {info['cost']} USD\n"
                f"- What to do: {info['todo']}\n"
            )
    sys.stdout.write(
        f"The Claude step could not run ({info['kind']}).\n\n"
        f"- Error: `{info['message']}`\n"
        f"- What to do: {info['todo']}\n"
        f"- Run: {os.environ.get('RUN_URL', '')}\n"
    )


if __name__ == "__main__":
    main()
