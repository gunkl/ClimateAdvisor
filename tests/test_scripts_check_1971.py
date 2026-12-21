"""``python scripts/test.py check``: argument parsing, step selection and the runner (Issue #1971).

Developer tooling only. Commands never really run: the machine (tools on PATH, subprocess) is replaced by a fake, so
these tests check which steps a flag selects, what a subset says about itself, and that a missing tool fails loudly.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent


def _load():
    spec = importlib.util.spec_from_file_location("ca_ci_check_run", REPO / "scripts" / "ci_check.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


cc = _load()
MANIFEST = cc.load_manifest()


def names(plan):
    return [s.name for s in plan.steps]


def plan_for(*argv):
    return cc.select_steps(MANIFEST, cc.parse_args(list(argv)))


class TestParse:
    def test_pytest_args_follow_double_dash(self):
        opts = cc.parse_args(["--tier", "unit", "--", "-k", "hot", "-x"])
        assert opts.tier == "unit"
        assert opts.pytest_args == ["-k", "hot", "-x"]

    def test_only_and_skip_accept_commas_and_repeats(self):
        opts = cc.parse_args(["--only", "validate,unit", "--only", "typing", "--skip", "ha"])
        assert opts.only == ["validate", "unit", "typing"]
        assert opts.skip == ["ha"]


class TestSelect:
    def test_default_is_every_step_and_not_a_subset(self):
        plan = plan_for()
        assert names(plan) == [s.name for s in MANIFEST.steps]
        assert not plan.subset and not plan.dropped

    def test_only_a_step_is_a_subset(self):
        plan = plan_for("--only", "ruff-check")
        assert names(plan) == ["ruff-check"]
        assert plan.subset

    def test_a_ci_job_name_stands_for_its_steps(self):
        plan = plan_for("--only", "lint")
        assert names(plan) == [
            "validate",
            "device-quirk-check",
            "ruff-check",
            "fix-markers-check",
            "ruff-format",
            "gitleaks",
            "i18n-node",
            "browser-node",
        ]

    def test_skip_removes_and_is_a_subset(self):
        plan = plan_for("--skip", "browser-node,ha")
        assert "ha" not in names(plan) and "browser-node" not in names(plan)
        assert plan.subset

    def test_skip_keeps_coverage_when_the_whole_suites_are_still_run(self):
        assert "coverage" in names(plan_for("--skip", "gitleaks"))

    def test_unknown_step_names_the_choices(self):
        with pytest.raises(ValueError, match="unknown step 'nope'.*ruff-check"):
            plan_for("--only", "nope")

    def test_tier_runs_just_that_tier_without_coverage(self):
        plan = plan_for("--tier", "ha")
        assert names(plan) == ["ha"]
        assert plan.partial_tests and plan.subset

    def test_changed_is_quick_steps_plus_unit_and_drops_coverage_when_asked_for(self):
        plan = plan_for("--changed")
        assert names(plan) == ["validate", "ruff-check", "ruff-format", "unit"]
        plan = plan_for("--changed", "--only", "unit,coverage")
        assert names(plan) == ["unit"]
        assert [d[0] for d in plan.dropped] == ["coverage"]

    def test_pytest_args_need_somewhere_to_go(self):
        with pytest.raises(ValueError, match="need --tier"):
            plan_for("--", "-k", "x")
        with pytest.raises(ValueError, match="pytest step"):
            plan_for("--only", "gitleaks", "--", "-k", "x")

    def test_tier_must_agree_with_only(self):
        with pytest.raises(ValueError, match="contradicts"):
            plan_for("--tier", "ha", "--only", "unit")

    def test_empty_selection_is_an_error(self):
        with pytest.raises(ValueError, match="no steps"):
            plan_for("--only", "unit", "--skip", "unit")


class TestPytestCommand:
    unit = next(s for s in MANIFEST.steps if s.name == "unit")

    def test_full_run_keeps_the_coverage_flags(self):
        argv = [*self.unit.commands[0]]
        plan = plan_for()
        assert cc.pytest_command(self.unit, argv, plan, cc.parse_args([]), []) == argv

    def test_partial_run_drops_coverage_and_adds_targets_and_args(self):
        argv = [*self.unit.commands[0]]
        opts = cc.parse_args(["--tier", "unit", "--", "-x"])
        out = cc.pytest_command(self.unit, argv, plan_for("--tier", "unit", "--", "-x"), opts, ["tests/test_a.py"])
        assert not [a for a in out if a.startswith("--cov")]
        assert out[-2:] == ["tests/test_a.py", "-x"]


class FakeMachine:
    """Records every command; ``fail`` names a substring of a command line that exits 1."""

    def __init__(self, tools=("uv", "node", "npm", "gitleaks", "git"), fail=()):
        self.tools, self.fail, self.calls = set(tools), list(fail), []

    def which(self, name):
        return f"/bin/{name}" if name in self.tools else None

    def run(self, cmd, **kwargs):
        line = " ".join(str(c) for c in cmd)
        self.calls.append(line)
        if line.endswith("--version") or line.endswith(" version"):
            return subprocess.CompletedProcess(cmd, 0, stdout=cc.load_manifest().tools["node"] + "\n")
        code = 1 if any(f in line for f in self.fail) else 0
        return subprocess.CompletedProcess(cmd, code, stdout="line one\nboom here\n" if code else "fine\n")


def run_check(machine, *argv, uv=("uv",)):
    lines: list[str] = []
    env = cc.Env(uv=lambda: list(uv) if uv else None, which=machine.which, run=machine.run, environ={}, osname="posix")
    code = cc.run_check(list(argv), lambda: list(uv), env=env, out=lines.append)
    return code, "\n".join(lines)


@pytest.fixture(autouse=True)
def _isolated_reports(tmp_path, monkeypatch):
    """Keep the step logs out of the repo's reports/ and pretend the coverage data exists."""
    monkeypatch.setattr(cc, "LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(cc, "REPO", tmp_path)
    (tmp_path / "reports").mkdir()
    for f in ("coverage.unit", "coverage.ha"):
        (tmp_path / "reports" / f).write_text("x")


class TestRun:
    def test_all_green_exits_zero_and_says_it_is_not_a_subset(self):
        machine = FakeMachine()
        code, out = run_check(machine, "--only", "validate,ruff-check")
        assert code == 0
        assert cc.SUBSET_BANNER in out
        assert out.count("ok  ") == 2
        full, full_out = run_check(
            FakeMachine(tools=("uv", "node", "npm", "gitleaks", "git")), "--skip", "browser-node"
        )
        assert cc.SUBSET_BANNER in full_out  # a skip is still a subset

    def test_a_full_run_has_no_subset_banner(self, monkeypatch):
        monkeypatch.setattr(cc, "find_chrome", lambda env: "/bin/chrome")
        code, out = run_check(
            FakeMachine(),
        )
        assert code == 0
        assert cc.SUBSET_BANNER not in out

    def test_failure_shows_the_tail_runs_the_rest_and_exits_nonzero(self):
        machine = FakeMachine(fail=("ruff check",))
        code, out = run_check(machine, "--only", "validate,ruff-check,ruff-format")
        assert code == 1
        assert "FAIL" in out and "boom here" in out and "FAILED: ruff-check" in out
        assert any("ruff format" in c for c in machine.calls), "later steps still run without --fail-fast"

    def test_fail_fast_stops_at_the_first_failure(self):
        machine = FakeMachine(fail=("ruff check",))
        code, _ = run_check(machine, "--fail-fast", "--only", "validate,ruff-check,ruff-format")
        assert code == 1
        assert not any("ruff format" in c for c in machine.calls)

    def test_missing_tool_fails_with_install_hint_and_runs_nothing(self):
        machine = FakeMachine(tools=("uv",))
        code, out = run_check(machine, "--only", "gitleaks")
        assert code == 1
        assert "gitleaks not found" in out and "Install:" in out
        assert not any("gitleaks dir" in c for c in machine.calls)

    def test_missing_uv_fails_every_uv_step(self):
        code, out = run_check(FakeMachine(tools=()), "--only", "ruff-check", uv=None)
        assert code == 1 and "uv not found" in out

    def test_no_chrome_fails_the_browser_step_with_a_hint(self, monkeypatch):
        monkeypatch.setattr(cc, "find_chrome", lambda env: None)
        code, out = run_check(FakeMachine(), "--only", "browser-node")
        assert code == 1 and "chrome not found" in out and "CA_CHROME" in out

    def test_different_node_version_warns_but_runs(self):
        machine = FakeMachine()
        machine.run_orig = machine.run

        def run(cmd, **kw):
            if " ".join(map(str, cmd)).endswith("--version"):
                return subprocess.CompletedProcess(cmd, 0, stdout="v20.1.0\n")
            return machine.run_orig(cmd, **kw)

        env = cc.Env(uv=lambda: ["uv"], which=machine.which, run=run, environ={}, osname="posix")
        lines: list[str] = []
        code = cc.run_check(["--only", "i18n-node"], lambda: ["uv"], env=env, out=lines.append)
        assert code == 0
        assert any("node 20.1.0 here, CI uses" in line for line in lines)

    def test_coverage_without_data_fails_and_says_which_steps_write_it(self, tmp_path):
        (tmp_path / "reports" / "coverage.ha").unlink()
        code, out = run_check(FakeMachine(), "--only", "coverage")
        assert code == 1 and "coverage.ha is missing" in out

    def test_list_marks_missing_tools(self):
        code, out = run_check(FakeMachine(tools=("uv",)), "--list")
        assert code == 0
        assert "gitleaks" in out and "missing: gitleaks" in out and "ready" in out

    def test_bad_flags_exit_two(self):
        code, out = run_check(FakeMachine(), "--only", "nope")
        assert code == 2 and "unknown step" in out

    def test_pytest_passthrough_reaches_the_test_command(self):
        machine = FakeMachine()
        code, _ = run_check(machine, "--tier", "unit", "--", "-k", "hot")
        assert code == 0
        line = next(c for c in machine.calls if "scripts/test.py unit" in c)
        assert line.endswith("-k hot") and "--cov" not in line

    def test_changed_with_no_changed_tests_says_so(self, monkeypatch):
        monkeypatch.setattr(cc, "changed_targets", lambda tier, base: [])
        code, out = run_check(FakeMachine(), "--changed", "--only", "unit")
        assert code == 0 and "no changed test files" in out


# -- gitleaks scans what CI's checkout would hold, not the whole working tree ----------------------------------------
def _load_gitleaks_script():
    spec = importlib.util.spec_from_file_location("ca_ci_gitleaks", REPO / "scripts" / "ci_gitleaks.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _git(repo, *args):
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


@pytest.fixture
def work_tree(tmp_path):
    """A real git repository: one tracked file, one untracked-not-ignored file, one ignored file, one deleted file."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.test")
    _git(repo, "config", "user.name", "t")
    (repo / ".gitignore").write_text(".deploy.env\nreports/\n", encoding="utf-8")
    (repo / ".gitleaks.toml").write_text("[extend]\nuseDefault = true\n", encoding="utf-8")
    (repo / "tracked.txt").write_text("tracked", encoding="utf-8")
    (repo / "gone.txt").write_text("gone", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "x")
    (repo / "gone.txt").unlink()
    (repo / "new_not_ignored.txt").write_text("fake-secret-in-an-untracked-file", encoding="utf-8")
    (repo / ".deploy.env").write_text("fake-secret-in-an-ignored-file", encoding="utf-8")
    (repo / "reports").mkdir()
    (repo / "reports" / "log.txt").write_text("fake-secret-in-an-ignored-dir", encoding="utf-8")
    return repo


def test_gitleaks_scans_tracked_and_untracked_files_but_never_an_ignored_one(work_tree):
    gl = _load_gitleaks_script()
    seen = {}

    def fake_run(cmd, **kwargs):
        if cmd[0] == "git":
            return subprocess.run(cmd, **kwargs)
        root = Path(kwargs["cwd"])
        seen["files"] = sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())
        seen["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, 0)

    code = gl.main([], repo=work_tree, run=fake_run, which=lambda name: "/bin/gitleaks")
    assert code == 0
    assert seen["files"] == [".gitignore", ".gitleaks.toml", "new_not_ignored.txt", "tracked.txt"]
    # the ignored file and the file deleted from the working tree are absent; nothing of .git is copied
    assert seen["cmd"][1:3] == ["dir", "."]
    assert seen["cmd"][seen["cmd"].index("--config") + 1] == str((work_tree / ".gitleaks.toml").resolve())
    for flag in ("--redact", "--no-banner", "--exit-code"):
        assert flag in seen["cmd"]  # the same flags as CI's step


def test_gitleaks_wrapper_passes_the_exit_code_through_and_reports_a_missing_tool(work_tree, capsys):
    gl = _load_gitleaks_script()

    def leaking(cmd, **kwargs):
        return subprocess.run(cmd, **kwargs) if cmd[0] == "git" else subprocess.CompletedProcess(cmd, 1)

    assert gl.main([], repo=work_tree, run=leaking, which=lambda name: "/bin/gitleaks") == 1
    assert gl.main([], repo=work_tree, run=leaking, which=lambda name: None) == 2
    assert "gitleaks not found" in capsys.readouterr().err


def test_the_manifest_runs_gitleaks_through_the_wrapper_but_keeps_the_ci_command_as_the_reference():
    step = next(s for s in MANIFEST.steps if s.name == "gitleaks")
    assert step.commands == [["{py}", "scripts/ci_gitleaks.py", "--config", ".gitleaks.toml"]]
    assert step.ci_contains and "gitleaks" in step.ci_contains[0]
    assert "gitleaks" in step.requires
