"""The device-profile enforcement checks (Issue #1973): quirk bugs must become profile tests, and profiles must be used.

Occupant view: a thermostat misbehaviour that was fixed once must stay fixed for that kind of device. Three guards:
every registered profile is exercised by a test in each tier it claims; a fix-history entry tagged ``device-quirk``
has a test that mentions it and uses a profile (``tools/check_device_quirk_tests.py``, also run in CI's lint job);
and ``tools/add_fix_entry.py --tag device-quirk`` writes the tag.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

from tools import check_device_quirk_tests as checker
from tools.sim_harness import device_profiles as dp

REPO = Path(__file__).resolve().parent.parent
THIS = Path(__file__).resolve()


def _tier_sources(tier: str) -> dict[Path, str]:
    """The files that count as tests of a tier: FakeHass = tests/ + simulation scenarios, real HA = tests_ha/."""
    globs = {dp.TIER_FAKEHASS: ("tests/**/*.py", "tools/simulations/**/*.json"), dp.TIER_REALHA: ("tests_ha/**/*.py",)}
    return {
        p: p.read_text(encoding="utf-8", errors="replace")
        for pattern in globs[tier]
        for p in REPO.glob(pattern)
        if p.is_file() and p != THIS
    }


@pytest.mark.parametrize("tier", dp.TIERS)
def test_every_profile_is_exercised_in_each_tier_it_claims(tier):
    sources = _tier_sources(tier)
    unexercised = [
        p.name
        for p in dp.profiles_for_tier(tier)
        if not any(checker.uses_profile(text, p.name) for text in sources.values())
    ]
    assert not unexercised, f"profiles claiming the {tier} tier with no test that uses them: {unexercised}"


def test_the_real_repository_passes_the_device_quirk_check():
    assert checker.check() == []
    assert checker.tagged_records(), "the backfilled device-quirk fixes are tagged"


def _repo_with(tmp_path: Path, record: dict, tests: dict[str, str]) -> tuple[Path, Path]:
    for rel, text in tests.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    history = tmp_path / "fix_history.jsonl"
    history.write_text(json.dumps(record) + "\n", encoding="utf-8")
    return tmp_path, history


def _problems(tmp_path, record, tests):
    repo, history = _repo_with(tmp_path, record, tests)
    return checker.check(repo, history)


_QUIRK = {"issue": 9001, "version_fixed": "1.0.0", "tags": ["device-quirk"]}


class TestCheckerCatchesTaggedFixesWithoutAProfileTest:
    def test_a_test_with_the_issue_and_a_profile_passes(self, tmp_path):
        assert _problems(tmp_path, _QUIRK, {"tests/test_x_9001.py": 'apply_to_fake_hass(h, E, "sensi_like")'}) == []
        assert (
            _problems(tmp_path, _QUIRK, {"tests_ha/test_y.py": '# Issue #9001\nbuild(device_profiles=["sensi_like"])'})
            == []
        )

    def test_a_scenario_counts(self, tmp_path):
        scenario = '{"issue": 9001, "device_profiles": ["cloud_late_echo"]}'
        assert _problems(tmp_path, _QUIRK, {"tools/simulations/pending/s.json": scenario}) == []

    def test_no_test_for_the_issue_fails(self, tmp_path):
        out = _problems(tmp_path, _QUIRK, {"tests/test_other.py": '"sensi_like"  # a test about #9002'})
        assert len(out) == 1 and "#9001" in out[0] and "sensi_like" in out[0]

    def test_a_test_for_the_issue_that_names_no_profile_fails(self, tmp_path):
        assert _problems(tmp_path, _QUIRK, {"tests/test_x_9001.py": "def test_it(): ...  # ad-hoc fake"})
        assert _problems(tmp_path, _QUIRK, {"tests/test_x_9001.py": '"no_such_profile"'})

    def test_an_issue_number_inside_a_longer_number_does_not_count(self, tmp_path):
        assert _problems(tmp_path, _QUIRK, {"tests/test_x.py": '"sensi_like" 19001 90010 9001.5'})

    def test_untagged_entries_are_not_checked(self, tmp_path):
        assert _problems(tmp_path, {"issue": 9001, "version_fixed": "1.0.0"}, {}) == []
        assert _problems(tmp_path, {"issue": 9001, "version_fixed": "1.0.0", "tags": ["timezone"]}, {}) == []


def _newer(**fields):
    return {"issue": 9100, "version_fixed": "1.0.73", **fields}


class TestKeywordRuleEnforcesTaggingGoingForward:
    @pytest.mark.parametrize(
        "title",
        [
            "Sensi thermostat ignored the mode",
            "Ecobee echoed the setpoint late",
            "Netatmo valve reads back a different setpoint",
            "Setpoint echo arrived after the window",
            "hvac_action missing on a Z-Wave thermostat",
            "Fan modes named differently by the thermostat",
            "A setpoint above max_temp was refused",
            "Thermostat rounding moved the setpoint",
            "Thermostat went unavailable during a write",
        ],
    )
    def test_a_newer_fix_that_reads_like_a_device_fix_must_be_tagged(self, title):
        out = checker.untagged_keyword_fixes([_newer(title=title)])
        assert len(out) == 1 and "#9100" in out[0] and "--tag device-quirk" in out[0]

    def test_the_scope_is_read_too(self):
        assert checker.untagged_keyword_fixes([_newer(title="Fix", scope_covered="handles an ecobee quirk")])

    def test_a_tag_an_exclusion_an_old_version_or_no_keyword_satisfies_it(self, monkeypatch):
        title = "Sensi thermostat ignored the mode"
        assert checker.untagged_keyword_fixes([_newer(title=title, tags=["device-quirk"])]) == []
        assert checker.untagged_keyword_fixes([_newer(title=title, version_fixed="1.0.72")]) == []
        assert checker.untagged_keyword_fixes([_newer(title=title, version_fixed="0.8.1")]) == []
        assert checker.untagged_keyword_fixes([_newer(title="Chart legend overlaps the axis")]) == []
        monkeypatch.setitem(checker.KEYWORD_EXCLUSIONS, 9100, "a documented reason")
        assert checker.untagged_keyword_fixes([_newer(title=title)]) == []

    def test_check_reports_an_untagged_keyword_fix(self, tmp_path):
        out = _problems(tmp_path, _newer(title="Ecobee echoed the setpoint late"), {})
        assert len(out) == 1 and "device-quirk" in out[0]

    def test_every_exclusion_has_a_reason(self):
        assert all(isinstance(r, str) and r.strip() for r in checker.KEYWORD_EXCLUSIONS.values())


class TestAddFixEntryTag:
    @staticmethod
    def _module(tmp_path, monkeypatch):
        spec = importlib.util.spec_from_file_location("add_fix_entry_1973", REPO / "tools" / "add_fix_entry.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        history = tmp_path / "fix_history.jsonl"
        history.write_text("", encoding="utf-8")
        monkeypatch.setattr(module, "_FIX_HISTORY_FILE", history)
        return module, history

    def _run(self, module, monkeypatch, *extra):
        argv = ["add_fix_entry.py", "--issue", "9001", "--version", "1.0.0", "--title", "t", "--scope", "s", *extra]
        monkeypatch.setattr(sys, "argv", argv)
        return module.main()

    def test_the_tag_is_written_once_next_to_any_other(self, tmp_path, monkeypatch):
        module, history = self._module(tmp_path, monkeypatch)
        assert (
            self._run(module, monkeypatch, "--tag", "device-quirk", "--tag", "device-quirk", "--tag", "timezone") == 0
        )
        assert json.loads(history.read_text(encoding="utf-8"))["tags"] == ["device-quirk", "timezone"]

    def test_there_is_no_separate_device_quirk_field_any_more(self, tmp_path, monkeypatch):
        module, history = self._module(tmp_path, monkeypatch)
        with pytest.raises(SystemExit):
            self._run(module, monkeypatch, "--device-quirk", "sensi_like")
        assert history.read_text(encoding="utf-8") == ""

    def test_untagged_entries_carry_no_key(self, tmp_path, monkeypatch):
        module, history = self._module(tmp_path, monkeypatch)
        assert self._run(module, monkeypatch) == 0
        assert "tags" not in json.loads(history.read_text(encoding="utf-8"))

    def test_no_record_in_the_history_still_uses_the_old_field(self):
        assert not [r["issue"] for r in checker._records() if "device_quirk" in r]
