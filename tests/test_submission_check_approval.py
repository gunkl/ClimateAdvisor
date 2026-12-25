"""The AI reads a first submission only after the maintainer approves it (.github/scripts/submission_check.py)."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest
import yaml

_ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("submission_check", _ROOT / ".github/scripts/submission_check.py")
sc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sc)

REPO = "o/r"
REVIEWER = {"protection_rules": [{"type": "required_reviewers", "reviewers": [{"type": "User"}]}]}


class Hub:
    """The parts of GitHub the check talks to."""

    def __init__(self, tmp_path, monkeypatch, **item):
        self.item = {"number": 7, "state": "open", "title": "Window open", "body": "It is cold.", "labels": []}
        self.item |= {"user": {"login": "new-one"}, "author_association": "NONE"} | item
        self.comments, self.earlier, self.environment, self.sha = [], [], REVIEWER, "a1"
        self.commands, self.out, self.dir = [], tmp_path / "out", tmp_path
        monkeypatch.setattr(sc, "_gh", self.gh)
        monkeypatch.setattr(sc, "_gh_paginated", lambda p: self.comments if "/issues/7/comments" in p else [])
        monkeypatch.setattr(sc.subprocess, "run", self.run)
        self.env = lambda **kw: [monkeypatch.setenv(k, str(v)) for k, v in kw.items()]
        self.env(GH_REPO=REPO, NUMBER=7, TRIGGER="opened", OUT_DIR=tmp_path, GITHUB_OUTPUT=self.out, STAGE="")
        self.env(CHECK_FILE=tmp_path / "check.json", AI_FILE=tmp_path / "ai_review.json")

    def gh(self, *args):
        path = " ".join(args)
        if "search/issues" in path:
            return {"items": self.earlier if "author:" in path else []}
        if "/environments/" in path:
            return self.environment
        return {"head": {"sha": self.sha}} if "/pulls/" in path else self.item

    def run(self, command, **kw):
        if "--body-file" in command or "PATCH" in command:
            self.commands.append((command, kw["input"]))
        return type("Done", (), {"stdout": ""})()

    def step(self, name):
        self.out.write_text("")
        sc.main(["x", name])
        return dict(line.split("=", 1) for line in self.out.read_text().splitlines())

    def answered(self):
        body = self.commands[-1][1]
        self.comments.append(
            {"id": 55, "user": {"login": sc.BOT_LOGIN}, "body": body, "created_at": "2026-12-24T00:00:00Z"}
        )


@pytest.fixture
def hub(tmp_path, monkeypatch):
    return lambda **item: Hub(tmp_path, monkeypatch, **item)


def _done(day, reason="completed", locked=False):
    return {"number": 1, "created_at": f"{day}T00:00:00Z", "state_reason": reason, "locked": locked}


@pytest.mark.parametrize(
    ("association", "earlier", "waits"),
    [
        ("NONE", [], "true"),
        ("NONE", [_done("2026-01-01")], "true"),  # one closed issue is no record
        ("NONE", [_done("2026-01-01")] * 3, "false"),
        ("NONE", [_done("2026-01-01", "not_planned")] * 5, "true"),
        ("NONE", [_done("2999-01-01")] * 3, "true"),  # all of it is recent
        ("NONE", [*[_done("2026-01-01")] * 5, _done("2026-01-01", locked=True)], "true"),
        ("CONTRIBUTOR", [], "false"),
        ("CONTRIBUTOR", [_done("2026-01-01", locked=True)], "true"),
        ("COLLABORATOR", [], "false"),
    ],
)
def test_who_waits(hub, association, earlier, waits):
    h = hub(author_association=association)
    h.earlier = earlier
    assert h.step("prepare")["waits"] == waits


def test_a_failed_lookup_waits_and_a_recheck_does_not(hub, monkeypatch):
    h = hub()
    h.env(TRIGGER="recheck")  # only the owner can
    assert h.step("prepare")["waits"] == "false"

    def broken(*args):
        raise sc.subprocess.CalledProcessError(1, "gh")

    monkeypatch.setattr(sc, "_gh", broken)
    assert not sc.is_known(h.item | {"author_association": "CONTRIBUTOR"}, REPO, sc.dt.datetime.now(sc.dt.UTC))


def test_the_form_check_comes_at_once_and_the_review_joins_it(hub):
    h = hub()
    h.step("prepare")
    h.env(STAGE="first")
    (h.dir / "ai_review.json").write_text('{"next_step": "Attach the file."}')
    h.step("post")
    command, text = h.commands[-1]
    assert "PATCH" not in command and "ai=0" in text and "the maintainer starts the review" in text
    assert "Attach the file" not in text
    h.answered()
    assert h.step("approved") == {"ok": "true"}
    h.env(STAGE="")
    h.step("post")
    command, text = h.commands[-1]
    assert f"repos/{REPO}/issues/comments/55" in command and "round=1 ai=1" in text and "Attach the file" in text
    assert len(h.commands) == 2


def test_nothing_is_added_without_an_answer_or_after_a_later_round(hub):
    h = hub()
    h.step("prepare")
    h.env(STAGE="first")
    h.step("post")
    h.answered()
    h.env(STAGE="")
    h.step("post")  # the review gave nothing usable
    assert len(h.commands) == 1
    (h.dir / "ai_review.json").write_text('{"next_step": "x"}')
    later = sc.make_marker(2, False, "issue", "new-one")
    h.comments.append({"id": 56, "user": {"login": sc.BOT_LOGIN}, "body": later})
    h.step("post")
    assert len(h.commands) == 1


@pytest.mark.parametrize("rules", [{}, {"protection_rules": []}, {"protection_rules": [{"type": "wait_timer"}]}])
def test_an_environment_without_a_reviewer_approves_nothing(hub, rules):
    h = hub()
    h.step("prepare")
    h.environment = rules
    assert h.step("approved") == {"ok": "false"}


def test_an_approval_does_not_cover_a_later_change(hub):
    for change in ({"body": "other"}, {"title": "other"}, {"state": "closed"}):
        h = hub()
        h.step("prepare")
        h.item |= change
        assert h.step("approved") == {"ok": "false"}, change
    h = hub()
    h.step("prepare")
    h.comments.append({"id": 1, "user": {"login": "new-one"}, "body": "more"})
    assert h.step("approved") == {"ok": "false"}
    h = hub(pull_request={})
    h.item["pull_request"] = {"url": "x"}
    h.step("prepare")
    assert h.step("approved") == {"ok": "true"}
    h.sha = "b2"
    assert h.step("approved") == {"ok": "false"}


def test_the_workflow_waits_before_the_ai():
    jobs = yaml.safe_load((_ROOT / ".github/workflows/submission-check.yml").read_text(encoding="utf-8"))["jobs"]
    assert jobs["approve"]["environment"] == sc.APPROVAL_ENVIRONMENT
    assert "write" not in jobs["approve"]["permissions"].values()
    for name in ("ai-review", "post"):
        assert "approve" in jobs[name]["needs"]
        assert "waits == 'false' || needs.approve.outputs.ok == 'true'" in jobs[name]["if"]
    assert "environment" not in jobs["ai-review"]  # it would change the login's subject
    first = jobs["first-answer"]["steps"][-1]
    assert first["env"]["STAGE"] == "first" and "AI_FILE" not in first["env"]
    assert json.dumps(jobs["first-answer"]).count("ai-review") == 0
