"""Issue #1970: the timezone / temperature-unit matrix, its markers and the enforcement that keeps it growing.

Occupant first: a household outside UTC / Fahrenheit is only protected by a test that runs in its zone or unit. These
tests check the machinery: the settings take effect in the run (a matrix leg that silently ran in UTC would prove
nothing), the PR matrix and the nightly in the workflows are the ones ``tools/tz_unit_matrix.py`` lists, the markers
are registered, a timezone or unit fix without a marked test fails the check, and the nightly skips itself when
``main`` has not moved.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml

from tools import check_fix_markers, nightly_skip_check, tz_unit_matrix

_ROOT = Path(__file__).resolve().parent.parent
_VALIDATE = yaml.safe_load((_ROOT / ".github/workflows/validate.yml").read_text(encoding="utf-8"))
_NIGHTLY = yaml.safe_load((_ROOT / ".github/workflows/nightly-tz-unit.yml").read_text(encoding="utf-8"))
_AUTOFIX = yaml.safe_load((_ROOT / ".github/workflows/nightly-autofix.yml").read_text(encoding="utf-8"))


# -- the settings take effect in the run --------------------------------------------------------------------------
@pytest.mark.tz_sensitive
def test_the_run_uses_the_home_assistant_zone_it_was_asked_to():
    """Prints and checks the effective zone, so a matrix leg that did not apply its zone fails instead of passing."""
    from homeassistant.util import dt as dt_util

    wanted = os.environ.get(tz_unit_matrix.ENV_HA_TZ, "").strip()
    print(f"effective Home Assistant zone: {dt_util.DEFAULT_TIME_ZONE!s}; asked for: {wanted or 'UTC (default)'}")
    assert str(dt_util.DEFAULT_TIME_ZONE) == (wanted or "UTC")
    assert str(dt_util.now().tzinfo) == (wanted or "UTC")


@pytest.mark.tz_sensitive
@pytest.mark.skipif(not hasattr(time, "tzset"), reason="the host clock zone can only be set on POSIX")
def test_the_run_uses_the_host_zone_it_was_asked_to():
    wanted = os.environ.get(tz_unit_matrix.ENV_HOST_TZ, "").strip()
    if not wanted:
        pytest.skip("no TZ set for this run")
    if not any(Path(d).is_dir() for d in ("/usr/share/zoneinfo", "/usr/lib/zoneinfo", "/usr/share/lib/zoneinfo")):
        pytest.skip("this machine's C library has no zone database (install tzdata); it would read TZ as UTC")
    # the host UTC offset of a winter and a summer date, against the zone's own tables
    from zoneinfo import ZoneInfo

    for stamp in (1_736_000_000, 1_752_000_000):  # 2025-01 and 2025-07
        expected = int(
            __import__("datetime").datetime.fromtimestamp(stamp, ZoneInfo(wanted)).utcoffset().total_seconds()
        )
        assert -time.localtime(stamp).tm_gmtoff == -expected


@pytest.mark.unit_sensitive
def test_the_unit_fixtures_follow_the_setting(ca_temp_unit, ca_ha_unit_system):
    wanted = tz_unit_matrix.temp_unit_setting()
    print(f"effective unit: {ca_temp_unit}; Home Assistant unit system: {ca_ha_unit_system}")
    assert ca_temp_unit == (wanted or "fahrenheit")
    assert ca_ha_unit_system == ("metric" if ca_temp_unit == "celsius" else "us")


def test_the_stub_zone_follows_the_environment_and_resets(monkeypatch):
    dt_mod = sys.modules["homeassistant.util.dt"]
    monkeypatch.setenv(tz_unit_matrix.ENV_HA_TZ, "Pacific/Auckland")
    dt_mod.reset()
    assert str(dt_mod.DEFAULT_TIME_ZONE) == "Pacific/Auckland"
    assert dt_mod.as_local(dt_mod.utcnow()).tzinfo is dt_mod.DEFAULT_TIME_ZONE
    monkeypatch.delenv(tz_unit_matrix.ENV_HA_TZ)
    dt_mod.reset()
    assert dt_mod.DEFAULT_TIME_ZONE is dt_mod.UTC  # unset: exactly the old default


def test_unset_settings_change_nothing():
    assert tz_unit_matrix.temp_unit_setting({}) is None
    assert tz_unit_matrix.ha_unit_system_setting({}) is None
    assert tz_unit_matrix.ha_time_zone({}) is None


@pytest.mark.parametrize(
    ("raw", "unit", "system"),
    [("F", "fahrenheit", "us"), ("c", "celsius", "metric"), ("Celsius", "celsius", "metric"), (" ", None, None)],
)
def test_the_unit_setting_accepts_either_spelling(raw, unit, system):
    env = {tz_unit_matrix.ENV_UNIT: raw}
    assert tz_unit_matrix.temp_unit_setting(env) == unit
    assert tz_unit_matrix.ha_unit_system_setting(env) == system


def test_a_bad_unit_or_zone_is_an_error_not_a_silent_default():
    with pytest.raises(ValueError, match="F or C"):
        tz_unit_matrix.temp_unit_setting({tz_unit_matrix.ENV_UNIT: "kelvin"})
    with pytest.raises(Exception, match="Not/AZone|No time zone"):
        tz_unit_matrix.ha_time_zone({tz_unit_matrix.ENV_HA_TZ: "Not/AZone"})


# -- the matrix in the workflows is the matrix in tools/tz_unit_matrix.py -------------------------------------------
def _pr_rows() -> list[dict]:
    return _VALIDATE["jobs"]["tz-matrix"]["strategy"]["matrix"]["include"]


def test_the_pr_job_runs_exactly_the_listed_combinations():
    rows = _pr_rows()
    assert [(r["host_tz"], r["ha_tz"], r["unit"], r["combo"]) for r in rows] == [
        (c.host_tz, c.ha_tz, c.unit, c.name) for c in tz_unit_matrix.PR_MATRIX
    ]
    assert [r["shard"] for r in rows] == list(range(1, len(rows) + 1))
    job = _VALIDATE["jobs"]["tz-matrix"]
    assert job["name"] == f"tz-matrix (${{{{ matrix.shard }}}}/{len(rows)})"
    assert job["env"] == {
        "TZ": "${{ matrix.host_tz }}",
        "CA_TEST_HA_TZ": "${{ matrix.ha_tz }}",
        "CA_TEST_TEMP_UNIT": "${{ matrix.unit }}",
        "CA_UNIT_WORKERS": "4",
        "CA_HA_WORKERS": "4",
    }


def test_every_listed_zone_and_the_celsius_row_are_in_the_pr_matrix():
    zones = {z for c in tz_unit_matrix.PR_MATRIX for z in (c.host_tz, c.ha_tz)}
    assert {
        "UTC",
        "America/Chicago",
        "Pacific/Auckland",
        "Asia/Kolkata",
        "Australia/Lord_Howe",
        "Pacific/Kiritimati",
    } <= zones
    assert [c.unit for c in tz_unit_matrix.PR_MATRIX].count("C") == 1
    assert any(c.host_tz != c.ha_tz for c in tz_unit_matrix.PR_MATRIX)  # the two clocks are separate axes
    assert all(c.why for c in tz_unit_matrix.PR_MATRIX + tz_unit_matrix.NIGHTLY_MATRIX)


def test_the_pr_job_is_in_the_gate_the_limits_and_the_timing_job():
    gate = _VALIDATE["jobs"]["validate-and-test"]
    assert "tz-matrix" in gate["needs"]
    assert "test '${{ needs.tz-matrix.result }}' = success" in gate["steps"][-1]["run"]
    assert "tz-matrix" in _VALIDATE["jobs"]["ci-timing"]["needs"]
    n = len(_pr_rows())
    minutes = _VALIDATE["jobs"]["tz-matrix"]["timeout-minutes"]
    for job in ("validate-and-test", "ha-real", "ci-timing"):
        step = next(s for s in _VALIDATE["jobs"][job]["steps"] if "ci_job_times.sh" in s.get("run", ""))
        assert f"tz-matrix (*/{n})={minutes}" in step["env"]["LIMITS"]


def test_the_pr_job_runs_the_marked_subset_in_both_tiers():
    steps = _VALIDATE["jobs"]["tz-matrix"]["steps"]
    runs = [s["run"] for s in steps if "scripts/test.py" in s.get("run", "")]
    assert any("scripts/test.py unit -m" in r for r in runs) and any("scripts/test.py ha -m" in r for r in runs)
    marks = {r["marks"] for r in _pr_rows()}
    assert marks == {"tz_sensitive", "unit_sensitive or tz_sensitive"}


def test_the_nightly_runs_the_listed_combinations_and_skips_when_nothing_changed():
    job = _NIGHTLY["jobs"]["unit-full"]
    inc = {r["combo"]: r for r in job["strategy"]["matrix"]["include"]}
    assert {c.name: (c.host_tz, c.ha_tz, c.unit) for c in tz_unit_matrix.NIGHTLY_MATRIX} == {
        k: (v["host_tz"], v["ha_tz"], v["unit"]) for k, v in inc.items()
    }
    assert sorted(job["strategy"]["matrix"]["combo"]) == sorted(inc)
    assert [c.unit for c in tz_unit_matrix.NIGHTLY_MATRIX].count("C") == 1
    for name in ("unit-full", "golden-celsius"):
        assert _NIGHTLY["jobs"][name]["needs"] == "changes"
        assert _NIGHTLY["jobs"][name]["if"] == "needs.changes.outputs.run == 'true'"
    changes = _NIGHTLY["jobs"]["changes"]["steps"][-1]
    assert changes["env"]["WORKFLOW_FILE"] == "nightly-tz-unit.yml"
    assert "tools/nightly_skip_check.py" in changes["run"]
    golden = _NIGHTLY["jobs"]["golden-celsius"]["steps"][-2]["run"]
    assert "tools/simulate.py --unit celsius" in golden
    on = _NIGHTLY.get("on", _NIGHTLY.get(True))
    assert "schedule" in on and "workflow_dispatch" in on
    # a failure names its combination, and the report job files it under the existing nightly-failure flow
    assert any("Timezone/unit combination" in s.get("run", "") for s in job["steps"])
    report = _NIGHTLY["jobs"]["report-failure"]
    assert set(report["needs"]) == {"changes", "unit-full", "golden-celsius"}


def test_the_autofix_workflow_listens_for_the_nightly_matrix():
    assert _NIGHTLY["name"] in _AUTOFIX[True if True in _AUTOFIX else "on"]["workflow_run"]["workflows"]
    cond = _AUTOFIX["jobs"]["diagnose"]["if"]
    assert ".github/workflows/nightly-tz-unit.yml" in cond


def test_the_markers_are_registered_in_both_tiers():
    for name in ("tz_sensitive", "unit_sensitive"):
        assert re.search(rf'"{name}:', (_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        assert re.search(rf"^\s+{name}:", (_ROOT / "tests_ha/pytest.ini").read_text(encoding="utf-8"), re.M)


def test_the_marked_subset_is_not_empty():
    counts = {m: 0 for m in check_fix_markers.TAG_MARKERS.values()}
    for f in check_fix_markers.load_test_files(_ROOT):
        for m in f.markers:
            counts[m] += 1
    assert all(n >= 10 for n in counts.values()), counts


# -- the enforcement check ------------------------------------------------------------------------------------------
def _file(path: str, text: str) -> check_fix_markers.SourceFile:
    return check_fix_markers.SourceFile(path, text, check_fix_markers._markers_in(text))


def test_the_repository_passes_its_own_check():
    assert check_fix_markers.check(check_fix_markers.read_records(), check_fix_markers.load_test_files(_ROOT)) == []


def test_every_issue_named_in_the_request_is_tagged():
    tagged = check_fix_markers.tagged_issues(check_fix_markers.read_records())
    for n in (107, 190, 323, 1199, 1244, 1607):
        assert "timezone" in tagged[n], n
    for n in (128, 439, 1015, 1018, 1021, 1038, 1063, 1360, 1397, 1403, 1410, 1477, 1554):
        assert "unit-system" in tagged[n], n


def test_a_timezone_fix_without_a_marked_test_fails_the_check():
    records = [{"issue": 9001, "version_fixed": "1.0.0", "tags": ["timezone"]}]
    unmarked = _file("tests/test_x_9001.py", "# Issue #9001\ndef test_a():\n    pass\n")
    problems = check_fix_markers.check(records, [unmarked])
    assert len(problems) == 1 and "#9001" in problems[0] and "tz_sensitive" in problems[0]


def test_the_wrong_marker_does_not_satisfy_the_check():
    records = [{"issue": 9001, "version_fixed": "1.0.0", "tags": ["unit-system"]}]
    wrong = _file(
        "tests/test_x.py", "import pytest\n# Issue #9001\n@pytest.mark.tz_sensitive\ndef test_a():\n    pass\n"
    )
    assert check_fix_markers.check(records, [wrong])


@pytest.mark.parametrize(
    "text",
    [
        "import pytest\n# Issue #9001\npytestmark = pytest.mark.tz_sensitive\n",
        "import pytest\n# #9001\n@pytest.mark.tz_sensitive\ndef test_a():\n    pass\n",
        "import pytest\n@pytest.mark.tz_sensitive\nclass TestA:\n    '''Issue 9001'''\n",
        "import pytest\npytestmark = [pytest.mark.house, pytest.mark.tz_sensitive]\n# (#9001)\n",
    ],
)
def test_a_marked_test_that_names_the_issue_satisfies_the_check(text):
    records = [{"issue": 9001, "version_fixed": "1.0.0", "tags": ["timezone"]}]
    assert check_fix_markers.check(records, [_file("tests/test_x.py", text)]) == []


def test_the_file_name_can_name_the_issue_and_a_merged_record_counts_every_issue():
    records = [{"issue": 9001, "merged_from": [9002], "version_fixed": "1.0.0", "tags": ["timezone"]}]
    marked = "import pytest\npytestmark = pytest.mark.tz_sensitive\n"
    assert check_fix_markers.check(records, [_file("tests/test_dst_9001.py", marked)]) == [
        "#9002 is tagged 'timezone' but no test file that names it carries @pytest.mark.tz_sensitive: mark its test "
        "(module pytestmark, class or function) so the timezone matrix runs it"
    ]


def test_an_issue_number_that_only_prefixes_another_does_not_count():
    records = [{"issue": 12, "version_fixed": "1.0.0", "tags": ["timezone"]}]
    marked = "import pytest\n# Issue #123\npytestmark = pytest.mark.tz_sensitive\n"
    assert check_fix_markers.check(records, [_file("tests/test_x.py", marked)])


def test_an_unknown_tag_is_reported():
    problems = check_fix_markers.check([{"issue": 1, "version_fixed": "1", "tags": ["dst"]}], [])
    assert problems and "unknown fix tag" in problems[0]


# -- Celsius replay vs a household that is already Celsius (Issue #1970) -------------------------------------------
def _tiny_scenario(**config):
    return {
        "name": "unit_boundary_probe",
        "config": {"comfort_heat": 68, "comfort_cool": 74, **config},
        "events": [{"time": "2026-01-15T12:00:00", "type": "temp_update", "indoor_f": 70.0, "outdoor_f": 50.0}],
    }


def test_only_a_celsius_replay_converts_at_the_entity_boundary_not_a_household_that_is_already_celsius():
    """A generated household sets ``temp_unit: celsius`` and already states its numbers in Celsius; converting them
    again would feed the engine nonsense. Only ``celsius_variant`` (a degrees-F scenario replayed on Celsius)
    asks for it."""
    from tools.sim_harness.celsius_replay import celsius_variant
    from tools.sim_harness.run_production import FakeHassSession

    native = FakeHassSession(_tiny_scenario(temp_unit="celsius"))
    assert native.fake_hass.sim_temp_unit == "fahrenheit"  # no conversion: the scenario is already in entity units
    replay = FakeHassSession(celsius_variant(_tiny_scenario()))
    assert replay.fake_hass.sim_temp_unit == "celsius"
    assert replay.config["temp_unit"] == "celsius"


def test_a_generated_celsius_household_is_not_replay_converted():
    from tools.sim_harness.generator import build_plan, skeleton_scenario

    seed = next(s for s in range(1, 200) if build_plan(s, "coordinator").unit == "celsius")
    scenario = skeleton_scenario(build_plan(seed, "coordinator"))
    assert scenario["config"]["temp_unit"] == "celsius" and "sim_replay_unit" not in scenario


def _newer(**fields):
    return {"issue": 9100, "version_fixed": "1.0.73", **fields}


@pytest.mark.parametrize(
    ("title", "tag"),
    [
        ("Grace end was an hour off across DST", "timezone"),
        ("Daylight saving change repeated an hour", "timezone"),
        ("Report date wrong in a negative UTC offset", "timezone"),
        ("Midnight rollover dropped a record", "timezone"),
        ("Setpoint shown in Fahrenheit on a Celsius install", "unit-system"),
        ("Setpoint shown in \u00b0C twice converted", "unit-system"),
        ("temp_unit ignored by the chart", "unit-system"),
    ],
)
def test_a_newer_fix_that_reads_like_a_timezone_or_unit_fix_must_be_tagged(title, tag):
    problems = check_fix_markers.untagged_keyword_fixes([_newer(title=title)])
    assert len(problems) >= 1 and all("#9100" in p for p in problems)
    assert any(f"--tag {tag}" in p for p in problems)
    assert check_fix_markers.check([_newer(title=title)], [])  # check() reports it too


def test_a_tag_or_an_exclusion_or_an_old_version_or_no_keyword_satisfies_the_keyword_rule(monkeypatch):
    tz = "Grace end was an hour off across DST"
    marked = _file("tests/test_x_9100.py", "import pytest\npytestmark = pytest.mark.tz_sensitive\n")
    assert check_fix_markers.check([_newer(title=tz, tags=["timezone"])], [marked]) == []  # tagged
    assert check_fix_markers.untagged_keyword_fixes([_newer(title=tz, version_fixed="1.0.72")]) == []  # baseline
    assert check_fix_markers.untagged_keyword_fixes([_newer(title=tz, version_fixed="0.9.1")]) == []  # history
    assert check_fix_markers.untagged_keyword_fixes([_newer(title="Fan stops when a door opens")]) == []
    monkeypatch.setitem(check_fix_markers.KEYWORD_EXCLUSIONS, 9100, "a documented reason")
    assert check_fix_markers.untagged_keyword_fixes([_newer(title=tz)]) == []  # excluded
    assert check_fix_markers.untagged_keyword_fixes([{**_newer(title=tz), "issue": 1, "merged_from": [9100]}]) == []


def test_the_keyword_rule_reads_the_scope_and_wants_the_tag_the_keyword_names():
    rec = _newer(title="Chart fix", scope_covered="converts Celsius setpoints", tags=["timezone"])
    problems = check_fix_markers.untagged_keyword_fixes([rec])
    assert len(problems) == 1 and "'unit-system'" in problems[0]


def test_every_exclusion_has_a_reason_and_no_repository_record_is_left_untagged():
    assert all(isinstance(r, str) and r.strip() for r in check_fix_markers.KEYWORD_EXCLUSIONS.values())
    assert check_fix_markers.untagged_keyword_fixes(check_fix_markers.read_records()) == []


def test_add_fix_entry_writes_a_tag(tmp_path, monkeypatch):
    from tools import add_fix_entry

    fh = tmp_path / "fix_history.jsonl"
    fh.write_text("", encoding="utf-8")
    monkeypatch.setattr(add_fix_entry, "_FIX_HISTORY_FILE", fh)
    monkeypatch.setattr(
        sys,
        "argv",
        ["add_fix_entry.py", "--issue", "5", "--version", "1.0.0", "--title", "t", "--scope", "s"]
        + ["--tag", "unit-system", "--tag", "timezone"],
    )
    assert add_fix_entry.main() == 0
    assert json.loads(fh.read_text(encoding="utf-8"))["tags"] == ["timezone", "unit-system"]


def test_a_tag_another_checker_owns_is_not_unknown_here_but_a_typo_is():
    assert check_fix_markers.check([{"issue": 1, "version_fixed": "1", "tags": ["device-quirk"]}], []) == []
    problems = check_fix_markers.check([{"issue": 1, "version_fixed": "1", "tags": ["timezne"]}], [])
    assert problems and "unknown fix tag 'timezne'" in problems[0] and "device-quirk" in problems[0]


def test_add_fix_entry_refuses_a_malformed_tag(tmp_path, monkeypatch, capsys):
    from tools import add_fix_entry

    fh = tmp_path / "fix_history.jsonl"
    fh.write_text("", encoding="utf-8")
    monkeypatch.setattr(add_fix_entry, "_FIX_HISTORY_FILE", fh)
    monkeypatch.setattr(
        sys,
        "argv",
        ["add_fix_entry.py", "--issue", "5", "--version", "1.0.0", "--title", "t", "--scope", "s"]
        + ["--tag", "Time Zone"],
    )
    with pytest.raises(SystemExit):
        add_fix_entry.main()
    assert fh.read_text(encoding="utf-8") == "" and "not a tag" in capsys.readouterr().err


def test_the_lint_job_runs_the_check():
    runs = " ".join(s.get("run", "") for s in _VALIDATE["jobs"]["lint"]["steps"])
    assert "tools/check_fix_markers.py" in runs


# -- the nightly's skip decision ------------------------------------------------------------------------------------
def _gh(head: str, last: str):
    def run(args: list[str]) -> str:
        return head if "commits/main" in args[1] else last

    return run


def test_a_manual_run_always_runs():
    run, message = nightly_skip_check.decide("workflow_dispatch", "o/r", "w.yml", _gh("a" * 40, "a" * 40))
    assert run and "by hand" in message


def test_the_night_is_skipped_when_main_is_the_commit_of_the_last_successful_run():
    run, message = nightly_skip_check.decide("schedule", "o/r", "w.yml", _gh("a" * 40, "a" * 40))
    assert not run and message.startswith("Skipping: main is still at aaaaaaaaaaaa")


def test_the_night_runs_when_main_moved_or_there_was_no_success_yet():
    assert nightly_skip_check.decide("schedule", "o/r", "w.yml", _gh("b" * 40, "a" * 40))[0]
    assert nightly_skip_check.decide("schedule", "o/r", "w.yml", _gh("b" * 40, ""))[0]


def test_the_night_runs_when_the_api_cannot_be_read():
    def broken(args):
        raise subprocess.CalledProcessError(1, "gh")

    run, message = nightly_skip_check.decide("schedule", "o/r", "w.yml", broken)
    assert run and "to be safe" in message
