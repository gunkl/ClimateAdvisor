"""Linux dev container (Issue #1974): pins agree with the workflows; scripts/devenv.py builds safe docker argv."""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
WORKFLOWS = REPO / ".github" / "workflows"
DEVENV_DIR = REPO / "dev_tools" / "devenv"


def _load():
    spec = importlib.util.spec_from_file_location("ca_devenv_script", REPO / "scripts" / "devenv.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


dv = _load()


def _pins() -> dict[str, str]:
    return dv.parse_versions((DEVENV_DIR / "versions.conf").read_text(encoding="utf-8"))


def _workflow_text() -> dict[str, str]:
    return {p.name: p.read_text(encoding="utf-8") for p in sorted(WORKFLOWS.glob("*.yml"))}


# ---------------------------------------------------------------------------------------------------------------
# Pins vs workflows
# ---------------------------------------------------------------------------------------------------------------


class TestPinsMatchWorkflows:
    def test_gitleaks_version_and_sha_match_validate_yml(self):
        text = _workflow_text()["validate.yml"]
        assert re.search(rf"GITLEAKS_VERSION: {re.escape(_pins()['GITLEAKS_VERSION'])}\b", text)
        assert re.search(rf"GITLEAKS_SHA256: {_pins()['GITLEAKS_SHA256']}\b", text)

    def test_every_node_version_in_workflows_matches_pin(self):
        found = {
            (name, v)
            for name, text in _workflow_text().items()
            for v in re.findall(r"node-version:\s*['\"]?([\d.]+)", text)
        }
        assert found, "no node-version found in any workflow"
        assert {v for _, v in found} == {_pins()["NODE_VERSION"]}, found

    def test_playwright_core_version_matches_validate_yml(self):
        text = _workflow_text()["validate.yml"]
        assert set(re.findall(r"playwright-core@([\d.]+)", text)) == {_pins()["PLAYWRIGHT_CORE_VERSION"]}

    def test_any_workflow_uv_version_matches_pin(self):
        # The workflows use setup-uv without a version (latest); if one is ever pinned, the image must follow.
        pinned = {
            v
            for text in _workflow_text().values()
            for v in re.findall(r"astral-sh/setup-uv@[^\n]*\n(?:[^\n]*\n)*?\s+version:\s*['\"]?([\d.]+)", text)
        }
        assert pinned <= {_pins()["UV_VERSION"]}, pinned

    def test_runner_image_is_ubuntu_latest_matching_base(self):
        runs_on = {v for t in _workflow_text().values() for v in re.findall(r"runs-on:\s*(\S+)", t)}
        assert "ubuntu-latest" in runs_on
        assert _pins()["UBUNTU_VERSION"] == "24.04"  # ubuntu-latest today; bump with the runner

    def test_checksums_look_like_sha256(self):
        pins = _pins()
        for key in ("UV_SHA256", "NODE_SHA256", "GITLEAKS_SHA256"):
            assert re.fullmatch(r"[0-9a-f]{64}", pins[key]), key

    def test_dockerfile_hardcodes_no_version(self):
        text = (DEVENV_DIR / "Dockerfile").read_text(encoding="utf-8")
        for key in _pins():
            assert f"ARG {key}" in text, key
        for value in (_pins()["NODE_VERSION"], _pins()["GITLEAKS_VERSION"], _pins()["UV_VERSION"]):
            assert value not in text, f"{value} hard-coded in Dockerfile"

    def test_browser_script_uses_the_same_checks_as_validate_yml(self):
        script = (DEVENV_DIR / "ca-browser-checks.sh").read_text(encoding="utf-8")
        ci = _workflow_text()["validate.yml"]
        for test in re.findall(r"node (tests/\S+\.cjs)", ci):
            assert f"node {test}" in script, test

    def test_build_context_is_minimal(self):
        ignore = (DEVENV_DIR / ".dockerignore").read_text(encoding="utf-8").split()
        assert "*" in ignore
        allowed = {p[1:] for p in ignore if p.startswith("!")}
        assert allowed == {"Dockerfile", "ca-browser-checks.sh"}

    def test_no_secrets_copied_into_the_image(self):
        text = (DEVENV_DIR / "Dockerfile").read_text(encoding="utf-8")
        copies = re.findall(r"^(?:COPY|ADD)\s+(?:--\S+\s+)*(\S+)", text, re.M)
        assert copies == ["ca-browser-checks.sh"]


class TestLineEndings:
    def test_gitattributes_forces_lf_for_linux_files(self):
        attrs = (REPO / ".gitattributes").read_text(encoding="utf-8")
        assert re.search(r"^\*\.sh\s+text eol=lf$", attrs, re.M)
        assert re.search(r"^Dockerfile\s+text eol=lf$", attrs, re.M)

    def test_every_tracked_shell_script_has_no_crlf_in_the_index_blob(self):
        # Working copies may be CRLF on Windows until renormalized; the dev image cares about the committed blob.
        import subprocess

        files = subprocess.run(
            ["git", "ls-files", "*.sh"], cwd=REPO, capture_output=True, text=True, check=False
        ).stdout.split()
        if not files:
            pytest.skip("not a git checkout")
        for f in files:
            blob = subprocess.run(["git", "show", f":{f}"], cwd=REPO, capture_output=True, check=False).stdout
            assert b"\r\n" not in blob, f"{f} is committed with CRLF"


# ---------------------------------------------------------------------------------------------------------------
# devenv.py
# ---------------------------------------------------------------------------------------------------------------


def _plan(tmp_path: Path, **kw):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True, exist_ok=True)
    layout = kw.pop("layout", dv.git_layout(repo))
    defaults = {
        "repo": repo,
        "image": "ca-devenv:abc",
        "layout": layout,
        "command": ["python", "scripts/test.py", "unit"],
        "snapshot": False,
        "tty": False,
        "interactive": False,
        "environ": {},
        "host_autocrlf": "true",
        "existing_secret_files": (),
        "empty_file": tmp_path / "empty",
    }
    defaults.update(kw)
    return dv.RunPlan(**defaults)


class TestEnvAllowlist:
    def test_only_allowlisted_names_are_forwarded(self):
        env = {
            "CA_HA_WORKERS": "4",
            "TZ": "UTC",
            "PATH": "C:\\x",
            "USERPROFILE": "C:\\Users\\a",
            "GITHUB_TOKEN": "secret",
            "ANTHROPIC_API_KEY": "secret",
            "AWS_SECRET_ACCESS_KEY": "secret",
            "CA_COMPONENT_ROOT": "C:\\old",
            "CA_WSL_DISTRO": "Ubuntu",
        }
        assert dv.passthrough_env(env) == ["CA_HA_WORKERS", "TZ"]

    def test_values_never_appear_in_argv(self, tmp_path):
        argv = dv.run_argv(_plan(tmp_path, environ={"CA_HA_WORKERS": "7", "GITHUB_TOKEN": "tok123"}))
        joined = " ".join(argv)
        assert "tok123" not in joined and "GITHUB_TOKEN" not in joined
        assert "CA_HA_WORKERS=7" not in joined
        assert argv[argv.index("CA_HA_WORKERS") - 1] == "-e"

    def test_memory_safe_defaults_unless_host_sets_them(self, tmp_path):
        argv = dv.run_argv(_plan(tmp_path))
        assert "CA_HA_WORKERS=2" in argv
        argv = dv.run_argv(_plan(tmp_path, environ={"CA_HA_WORKERS": "4"}))
        assert "CA_HA_WORKERS=2" not in argv and "CA_HA_WORKERS" in argv


class TestGitLayout:
    def test_main_checkout(self, tmp_path):
        (tmp_path / ".git").mkdir()
        layout = dv.git_layout(tmp_path)
        assert layout.kind == "main" and layout.container_git_dir() is None

    def test_worktree_pointer_with_forward_slash_path(self, tmp_path):
        common = tmp_path / "main" / ".git"
        (common / "worktrees" / "feat-x").mkdir(parents=True)
        wt = tmp_path / "wt"
        wt.mkdir()
        # git on Windows writes forward slashes
        (wt / ".git").write_text(f"gitdir: {(common / 'worktrees' / 'feat-x').as_posix()}\n", encoding="utf-8")
        layout = dv.git_layout(wt)
        assert layout.kind == "worktree" and layout.host_git == common and layout.worktree_name == "feat-x"
        assert layout.container_git_dir() == "/ca-git-common/worktrees/feat-x"

    def test_relative_pointer(self, tmp_path):
        common = tmp_path / "main" / ".git"
        (common / "worktrees" / "w1").mkdir(parents=True)
        wt = tmp_path / "wt"
        wt.mkdir()
        (wt / ".git").write_text("gitdir: ../main/.git/worktrees/w1\n", encoding="utf-8")
        assert dv.git_layout(wt).worktree_name == "w1"

    def test_windows_pointer_text_parses(self):
        text = "gitdir: C:/Users/me/My Project/ClimateAdvisor/.git/worktrees/issue-1974\n"
        assert dv.parse_gitdir_pointer(text) == "C:/Users/me/My Project/ClimateAdvisor/.git/worktrees/issue-1974"
        assert dv.parse_gitdir_pointer("not a pointer") is None

    def test_rejects_non_checkout_and_odd_pointer(self, tmp_path):
        with pytest.raises(dv.DevenvError):
            dv.git_layout(tmp_path)
        (tmp_path / ".git").write_text("gitdir: /somewhere/else\n", encoding="utf-8")
        with pytest.raises(dv.DevenvError):
            dv.git_layout(tmp_path)

    @staticmethod
    def _worktree(tmp_path):
        common = tmp_path / "main" / ".git"
        (common / "worktrees" / "w1").mkdir(parents=True)
        wt = tmp_path / "wt"
        wt.mkdir()
        (wt / ".git").write_text(f"gitdir: {(common / 'worktrees' / 'w1').as_posix()}\n", encoding="utf-8")
        return common, wt

    @pytest.mark.parametrize("snapshot", [False, True])
    def test_worktree_argv_mounts_a_generated_dotgit_file_and_the_common_dir(self, tmp_path, snapshot):
        common, wt = self._worktree(tmp_path)
        layout = dv.git_layout(wt)
        pointer = tmp_path / "dotgit"
        pointer.write_text(dv.git_pointer_text(layout), encoding="utf-8")
        argv = dv.run_argv(_plan(tmp_path, repo=wt, layout=layout, snapshot=snapshot, git_pointer=pointer))
        assert f"type=bind,source={common},target=/ca-git-common,readonly" in argv
        assert f"type=bind,source={pointer},target=/work/.git,readonly" in argv
        assert (f"type=bind,source={pointer},target=/src/.git,readonly" in argv) == snapshot
        assert pointer.read_text(encoding="utf-8") == "gitdir: /ca-git-common/worktrees/w1\n"

    @pytest.mark.parametrize("snapshot", [False, True])
    def test_main_argv_mounts_git_dir_readonly_at_work_in_both_modes(self, tmp_path, snapshot):
        plan = _plan(tmp_path, snapshot=snapshot)
        argv = dv.run_argv(plan)
        assert f"type=bind,source={plan.repo / '.git'},target=/work/.git,readonly" in argv
        assert (f"type=bind,source={plan.repo / '.git'},target=/src/.git,readonly" in argv) == snapshot

    @pytest.mark.parametrize("snapshot", [False, True])
    @pytest.mark.parametrize("kind", ["main", "worktree"])
    def test_no_git_environment_leaks_into_the_container(self, tmp_path, kind, snapshot):
        # GIT_DIR / GIT_WORK_TREE / GIT_CONFIG_* are inherited by every git a test starts in its own temporary repo
        # and point it at the real, read-only one (the `git init` failures, Issue #1974); git must walk up instead.
        kwargs = {}
        if kind == "worktree":
            _, wt = self._worktree(tmp_path)
            layout = dv.git_layout(wt)
            pointer = tmp_path / "dotgit"
            pointer.write_text(dv.git_pointer_text(layout), encoding="utf-8")
            kwargs = {"repo": wt, "layout": layout, "git_pointer": pointer}
        argv = dv.run_argv(_plan(tmp_path, snapshot=snapshot, environ={"GIT_DIR": "x", "GIT_WORK_TREE": "y"}, **kwargs))
        assert not [
            a for a in argv if a.startswith(("GIT_DIR", "GIT_WORK_TREE", "GIT_CONFIG", "GIT_INDEX", "GIT_COMMON"))
        ]
        assert "GIT_OPTIONAL_LOCKS=0" in argv

    def test_worktree_without_generated_pointer_is_an_error(self, tmp_path):
        _, wt = self._worktree(tmp_path)
        with pytest.raises(dv.DevenvError):
            dv.run_argv(_plan(tmp_path, repo=wt, layout=dv.git_layout(wt)))

    def test_pointer_text_is_none_for_a_main_checkout(self, tmp_path):
        (tmp_path / ".git").mkdir()
        assert dv.git_pointer_text(dv.git_layout(tmp_path)) is None

    def test_gitconfig_is_a_mounted_global_file(self, tmp_path):
        cfg = tmp_path / "gitconfig"
        argv = dv.run_argv(_plan(tmp_path, gitconfig=cfg))
        assert f"type=bind,source={cfg},target=/home/dev/.gitconfig,readonly" in argv
        text = dv.gitconfig_text("true")
        assert "directory = *" in text and "filemode = false" in text and "autocrlf = true" in text
        assert "autocrlf" not in dv.gitconfig_text(None)

    def test_snapshot_script_starts_from_a_clean_tree_but_keeps_venvs_and_git(self):
        script = dv.SNAPSHOT_SCRIPT
        assert "-maxdepth 1" in script and "! -name '.git'" in script
        assert all(f"! -name '{v}'" in script for v in dv.VENV_DIRS)

    def test_snapshot_script_has_no_git_env_and_normalizes_shell_scripts(self):
        assert "GIT_" not in dv.SNAPSHOT_SCRIPT
        assert "sed -i 's/\\r$//'" in dv.SNAPSHOT_SCRIPT


class TestRunArgv:
    def test_argv_is_a_list_of_strings_with_command_last_and_unmodified(self, tmp_path):
        cmd = ["bash", "-c", "echo 'a b'; rm -rf /"]
        argv = dv.run_argv(_plan(tmp_path, command=cmd))
        assert all(isinstance(a, str) for a in argv)
        assert argv[-3:] == cmd

    def test_venvs_and_cache_are_volumes_never_host_paths(self, tmp_path):
        plan = _plan(tmp_path)
        argv = dv.run_argv(plan)
        names = dv.volume_names(plan.repo)
        assert f"type=volume,source={names['.venv-test']},target=/work/.venv-test" in argv
        assert f"type=volume,source={names['.venv-test-ha']},target=/work/.venv-test-ha" in argv
        assert f"type=volume,source={names['cache']},target=/home/dev/.cache" in argv
        assert all(n.startswith("ca-devenv-") for n in names.values())

    def test_no_ssh_mount_and_runs_as_non_root(self, tmp_path):
        argv = dv.run_argv(_plan(tmp_path))
        assert not any(".ssh" in a for a in argv)
        assert argv[argv.index("--user") + 1] == "dev"

    def test_secret_files_are_masked_in_both_modes(self, tmp_path):
        plan = _plan(tmp_path, existing_secret_files=(".deploy.env",))
        assert f"type=bind,source={plan.empty_file},target=/work/.deploy.env,readonly" in dv.run_argv(plan)
        # Snapshot mode bind-mounts the host checkout read-only at /src: its secrets must be masked there too.
        snap_plan = _plan(tmp_path, existing_secret_files=(".deploy.env",), snapshot=True)
        snap = dv.run_argv(snap_plan)
        assert f"type=bind,source={snap_plan.empty_file},target=/src/.deploy.env,readonly" in snap
        assert not any(a.endswith("target=/work/.deploy.env,readonly") for a in snap)

    def test_snapshot_mode_mounts_source_readonly_and_passes_command_as_args(self, tmp_path):
        plan = _plan(tmp_path, snapshot=True, command=["python", "x; y"])
        argv = dv.run_argv(plan)
        assert f"type=bind,source={plan.repo},target=/src,readonly" in argv
        assert any(a.startswith("type=volume") and a.endswith("target=/work") for a in argv)
        assert argv[-2:] == ["python", "x; y"] and "ca-devenv-snapshot" in argv
        assert "x; y" not in dv.SNAPSHOT_SCRIPT

    def test_memory_cap_default_and_override(self, tmp_path):
        argv = dv.run_argv(_plan(tmp_path))
        assert argv[argv.index("--memory") + 1] == "4g" and argv[argv.index("--memory-swap") + 1] == "4g"
        argv = dv.run_argv(_plan(tmp_path, memory="6g"))
        assert argv[argv.index("--memory") + 1] == "6g" and argv[argv.index("--memory-swap") + 1] == "6g"

    def test_tty_flags(self, tmp_path):
        argv = dv.run_argv(_plan(tmp_path, tty=True, interactive=True))
        assert "-i" in argv and "-t" in argv
        argv = dv.run_argv(_plan(tmp_path))
        assert "-i" not in argv and "-t" not in argv

    def test_unmountable_paths_are_refused(self, tmp_path):
        with pytest.raises(dv.DevenvError):
            dv.bind(tmp_path / "a,b", "/x")


class TestBuild:
    def test_build_args_include_every_pin_and_python(self):
        args = dv.build_args(_pins(), "3.14")
        pairs = [args[i + 1] for i in range(0, len(args), 2)]
        assert "PYTHON_VERSION=3.14" in pairs and f"NODE_VERSION={_pins()['NODE_VERSION']}" in pairs
        assert all(a == "--build-arg" for a in args[::2])

    def test_image_tag_changes_with_content_not_line_endings(self):
        a = dv.image_tag({"Dockerfile": b"FROM x\nRUN y\n"})
        assert a == dv.image_tag({"Dockerfile": b"FROM x\r\nRUN y\r\n"})
        assert a != dv.image_tag({"Dockerfile": b"FROM x\nRUN z\n"})

    def test_python_version_comes_from_repo_file(self):
        assert dv._python_version(REPO) == (REPO / ".python-version").read_text().strip()

    def test_parse_versions_rejects_garbage(self):
        with pytest.raises(dv.DevenvError):
            dv.parse_versions("no equals sign")


class TestModeDefaults:
    """``run`` is CI-like by default (a fresh copy); ``shell`` keeps the live checkout so edits made in it survive."""

    def test_run_defaults_to_snapshot(self):
        assert dv._parser().parse_args(["run"]).snapshot is True

    def test_run_bind_uses_the_live_checkout(self):
        assert dv._parser().parse_args(["run", "--bind"]).snapshot is False

    def test_run_still_accepts_snapshot(self):
        assert dv._parser().parse_args(["run", "--snapshot"]).snapshot is True

    def test_run_rejects_both_modes(self):
        with pytest.raises(SystemExit):
            dv._parser().parse_args(["run", "--bind", "--snapshot"])

    def test_shell_defaults_to_the_live_checkout(self):
        assert dv._parser().parse_args(["shell"]).snapshot is False
        assert dv._parser().parse_args(["shell", "--snapshot"]).snapshot is True
