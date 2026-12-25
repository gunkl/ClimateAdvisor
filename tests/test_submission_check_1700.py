"""Issue #1700: on round 2 of the submission check, the author's replies count towards the form's parts.

The fixture is #1560, where the round-2 comment ignored the reporter's thorough reply and asked for the form again.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
_SCRIPT = _ROOT / ".github" / "scripts" / "submission_check.py"
_spec = importlib.util.spec_from_file_location("submission_check_1700", _SCRIPT)
sc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sc)

_FIX = _ROOT / "tests" / "fixtures" / "submission_check_1560"
BODY = (_FIX / "issue_body.md").read_text(encoding="utf-8")
REPLY = (_FIX / "author_reply.md").read_text(encoding="utf-8")
FORM_REQUEST = "bug or feature form"


# ------------------------------------------------------------------------------------------------ round context


# ------------------------------------------------------------------------------------------------ deterministic


class TestRepliesCount:
    def test_round_1_still_asks_for_the_form(self):
        findings, _ = sc.check_issue(BODY, False)
        assert len(findings) == 1 and FORM_REQUEST in findings[0]["text"]

    def test_round_2_does_not_repeat_the_form_request_1560(self):
        """The reply gave every part of the form, so the script has nothing left to ask."""
        findings, labels = sc.check_issue(BODY, True, comments=[REPLY], round_no=2)
        assert findings == [] and labels == set()

    def test_round_2_names_only_the_parts_still_missing(self):
        reply = "Thanks. At home the house got cold overnight. I expected heat. Evidence: logs attached."
        findings, _ = sc.check_issue(
            BODY.replace("0.8.60", "x").replace("0.9.34", "y"), True, comments=[reply], round_no=2
        )
        assert len(findings) == 1
        text = findings[0]["text"]
        assert FORM_REQUEST not in text
        assert "Climate Advisor version" in text and "Home Assistant version" in text
        assert "experienced" not in text and "expected" not in text

    def test_round_2_without_a_reply_is_unchanged(self):
        # an edit with no reply: the body alone is judged, as on round 1
        findings, _ = sc.check_issue(BODY, False, comments=[], round_no=2)
        assert FORM_REQUEST in findings[0]["text"]

    def test_a_form_field_answered_in_a_reply_counts_on_round_2(self):
        fields = {
            sc.F_EVIDENCE_KIND: sc.KIND_SAW,
            sc.F_EXPERIENCE: "The house was cold in the morning.",
            sc.F_EXPECTED: "Heat stays armed.",
            sc.F_WHEN: "2026-11-12 00:20 EST",
            sc.F_CA_VERSION: "_No response_",
            sc.F_LATEST: sc.LATEST_MAIN,
            sc.F_LATEST_DETAIL: "Read the code on main.",
            sc.F_HA_VERSION: "2026.11.2",
            sc.F_HARDWARE: "Nest",
            sc.F_EVIDENCE: "_No response_",
            sc.F_HYPOTHESIS: "_No response_",
            sc.F_CHECKS: "- [X] I checked the scope facts.",
        }
        body = "\n\n".join(f"### {k}\n\n{v}" for k, v in fields.items())
        reply = "Climate Advisor 0.9.71. [diag.json](https://github.com/user-attachments/files/5/diag.json)"
        assert len(sc.check_issue(body, True, comments=[reply], round_no=1)[0]) == 2
        assert sc.check_issue(body, True, comments=[reply], round_no=2)[0] == []
        assert len(sc.check_issue(body, True, comments=["thanks"], round_no=2)[0]) == 2


# ------------------------------------------------------------------------------------------------ composer


# ------------------------------------------------------------------------------------------------ prepare


# ------------------------------------------------------------------------------------------------ workflow prompt


def test_a_home_assistant_version_is_not_taken_for_climate_advisors():
    assert "your Climate Advisor version" in sc.form_parts_missing(["Home Assistant version 2026.11.2"])
    assert "your Climate Advisor version" not in sc.form_parts_missing(["Climate Advisor **0.8.60**"])
