"""Issue #1625: say why the nightly auto-diagnosis could not run.

The Claude action hides Claude's output (this repo is public), so a failed run only said "is_error:true". This script
reads the action's execution file and takes out JUST the final error message -- never the transcript -- redacts
anything token-like, names the kind of failure and what to do, appends that to the job summary, and prints the
comment for the nightly-failure issue on stdout.

Issue #1764: with ``--denials`` it instead lists the tool calls the permission rules refused (tool name and a short,
redacted form of the attempted input -- never their output or the transcript) in the job summary and the log, so the
agent's allow-list can be tuned. It always exits 0.

With ``--no-comment`` it prints the comment for a diagnosis that ended without posting anything on the issue (run
48137493788 for #1848 ended cleanly after 28 turns, said nothing on the issue, and its refused tool calls were only in
the job log): that it finished (or, by OUTCOME, the Claude step's outcome, was stopped or ended with an error) without
a diagnosis, the same redacted list of refused tool calls as ``--denials``, and the run link. Never the transcript.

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
        "this repository, workflow and event, then re-run this diagnosis from Actions -> Nightly failure "
        "auto-diagnosis -> Run workflow with this issue number.",
    ),
    (
        "out of credit",
        ("credit balance",),
        "The Anthropic organization behind the workload identity federation rule is out of credit. Add credit in the "
        "Claude Console (Billing) for that organization, then re-run this diagnosis from Actions -> Nightly failure "
        "auto-diagnosis -> Run workflow with this issue number.",
    ),
    (
        "usage limit",
        ("usage limit", "rate limit", "429", "limit reached", "hit your"),
        "The Claude subscription behind the token hit its usage limit. Re-run this diagnosis after the limit resets.",
    ),
    (
        "API unavailable",
        ("overloaded", "529", "service unavailable", "503"),
        "The Claude API was overloaded or unavailable. Re-run this diagnosis later.",
    ),
    (
        "turn limit",
        ("max_turns", "max turns"),
        "The diagnosis used all its turns without finishing. Read the run, then diagnose by hand or re-run.",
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
    # Issue #1760: this text is posted on the issue as github-actions[bot], which the auto-diagnosis trusts. "<" is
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


def _denial_records(messages: list[dict]) -> list[dict]:
    result = next((m for m in reversed(messages) if m.get("type") == "result"), {})
    return [d for d in result.get("permission_denials") or [] if isinstance(d, dict)]


def denials(messages: list[dict], limit: int = 50) -> list[str]:
    """Issue #1764: the refused tool calls of the last result message, as "Tool: input" lines (redacted, short)."""
    lines = []
    for d in _denial_records(messages)[:limit]:
        tool = redact(str(d.get("tool_name") or "?"), 60)
        inp = d.get("tool_input")
        if isinstance(inp, dict):
            inp = inp.get("command") or inp.get("file_path") or inp.get("pattern") or json.dumps(inp, sort_keys=True)
        lines.append(f"{tool}: {redact(str(inp or ''), 200)}")
    return lines


def _exec_path() -> Path:
    path = Path(os.environ.get("EXEC_FILE") or "")
    if not path.is_file():
        path = Path(os.environ.get("RUNNER_TEMP", ".")) / "claude-execution-output.json"
    return path


def main_denials() -> None:
    lines = denials(load_messages(_exec_path()))
    text = f"### Auto-diagnosis: {len(lines)} tool call(s) refused by the allow-list\n\n" + "".join(
        f"- `{line}`\n" for line in lines
    )
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as fh:
            fh.write(text)
    sys.stdout.write(text)


# the Claude step's outcome (steps.claude.outcome) -> how the note says the diagnosis ended
_ENDED = {"cancelled": "was stopped", "failure": "ended with an error"}


def no_comment_text(messages: list[dict], run_url: str, outcome: str = "") -> str:
    """The comment for a diagnosis that ended without posting one: refused tool calls only, never the transcript."""
    total = len(_denial_records(messages))
    lines = denials(messages)
    result = next((m for m in reversed(messages) if m.get("type") == "result"), {})
    turns = result.get("num_turns")
    after = f" after {redact(str(turns), 10)} turns" if turns is not None else ""
    ended = _ENDED.get(outcome, "finished")
    text = f"The automatic diagnosis of this nightly failure {ended}{after} without posting a diagnosis here.\n\n"
    if lines:
        shown = f" (the first {len(lines)} are listed)" if total > len(lines) else ""
        text += (
            f"Its permission rules refused {total} of its tool calls{shown}, which may be why it did not finish:\n\n"
            + "".join(f"- `{line}`\n" for line in lines)
            + "\n"
        )
    else:
        text += "No tool call was refused.\n\n"
    return text + f"A person needs to look at this failure. Run: {run_url}\n"


def main_no_comment() -> None:
    text = no_comment_text(load_messages(_exec_path()), os.environ.get("RUN_URL", ""), os.environ.get("OUTCOME", ""))
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as fh:
            fh.write("### Auto-diagnosis ended without posting a comment\n\n" + text)
    sys.stdout.write(text)


def main() -> None:
    info = summarize(load_messages(_exec_path()))
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as fh:
            fh.write(
                f"### Auto-diagnosis could not run: {info['kind']}\n\n"
                f"- Error: `{info['message']}`\n"
                f"- Result subtype: `{info['subtype']}`, turns: {info['turns']}, cost: {info['cost']} USD\n"
                f"- What to do: {info['todo']}\n"
            )
    sys.stdout.write(
        f"The automatic diagnosis of this nightly failure could not run ({info['kind']}).\n\n"
        f"- Error: `{info['message']}`\n"
        f"- What to do: {info['todo']}\n"
        f"- Run: {os.environ.get('RUN_URL', '')}\n"
    )


if __name__ == "__main__":
    if "--denials" in sys.argv[1:]:
        main_denials()
    elif "--no-comment" in sys.argv[1:]:
        main_no_comment()
    else:
        main()
