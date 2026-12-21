#!/usr/bin/env python3
"""Linux dev container matching CI (Issue #1974): run the Linux-only checks from Windows or Linux.

    python scripts/devenv.py [--repo PATH] build [--no-cache]
    python scripts/devenv.py [--repo PATH] shell [--snapshot]
    python scripts/devenv.py [--repo PATH] run [--bind] -- <command...>
    python scripts/devenv.py [--repo PATH] clean [--all] --yes

The image (``dev_tools/devenv/``) is Ubuntu 24.04 with uv, Python from ``.python-version``, Node 22.12.0, gitleaks and
Google Chrome, all pinned in ``dev_tools/devenv/versions.conf``. ``run`` starts a throwaway container with:

* the checkout bind-mounted at ``/work`` (edit on Windows, run on Linux);
* the checkout's git directory mounted read-only, so ``git status/log/diff`` work from the main checkout and from any
  worktree. A worktree's ``.git`` file holds a host path that means nothing in the container, so a generated ``.git``
  file pointing into the mounted common directory is mounted over it: ``/work`` looks like an ordinary checkout and
  every tool finds the repository (and its ``.gitignore``) by walking up. The host's ``.git`` is never modified;
* Linux venvs (``.venv-test``, ``.venv-test-ha``) and every cache in named ``ca-devenv-*`` Docker volumes, so nothing
  Linux-built lands in the Windows tree (Docker leaves the two empty, gitignored venv mount-point directories);
* a memory cap (``--memory``, default 4g, swap off; ``CA_DEVENV_MEMORY``) so a runaway suite cannot starve the host;
* only an allowlist of host environment variables (``CA_*`` test knobs, ``TZ``, ...), never the whole environment;
* the host's secret files (``.deploy.env`` ...) masked with an empty file. No ``~/.ssh`` is ever mounted.

Snapshot mode copies the working tree (tracked plus untracked-not-ignored files, so ignored secrets never go in) into a
volume and runs there, a fresh copy every run like a CI checkout; ``reports/`` and ``.coverage*`` are copied back to
``reports/devenv-snapshot/``. ``run`` uses it by default (``--bind`` runs on the live checkout instead, for quick
inner-loop runs); ``shell`` defaults to the live checkout so edits made in it are kept (``--snapshot`` to copy).

Standard library only. Docker arguments are always built as lists.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

SCRIPT_REPO = Path(__file__).resolve().parent.parent
DEVENV_DIR = Path("dev_tools") / "devenv"
IMAGE_REPO = "ca-devenv"
VOLUME_PREFIX = "ca-devenv-"
LABEL = "ca.devenv=1"
CONTAINER_HOME = "/home/dev"
WORK = "/work"
SRC = "/src"
GIT_COMMON = "/ca-git-common"
OUT = "/out"
SNAPSHOT_OUT_DIR = Path("reports") / "devenv-snapshot"
# Memory cap for every container this tool starts (swap disabled by setting memory-swap equal). Override with
# --memory or CA_DEVENV_MEMORY, e.g. 6g.
DEFAULT_MEMORY = "4g"

# Venv directory names scripts/test.py uses (UV_PROJECT_ENVIRONMENT = REPO/<name>); a volume is mounted over each.
VENV_DIRS = (".venv-test", ".venv-test-ha")
# Gitignored files that hold credentials; masked in the bind mount so the container cannot read them.
SECRET_FILES = (".deploy.env", ".env", "tools/.env")

# Host environment variables forwarded into the container (by name, so values never appear on a command line).
ENV_ALLOW_PREFIXES = ("CA_",)
ENV_ALLOW_NAMES = ("TZ", "CI", "PYTHONHASHSEED", "COVERAGE_FILE", "NO_COLOR", "FORCE_COLOR")
# CA_* knobs that carry host paths or host tooling and mean nothing inside the container.
ENV_DENY = ("CA_COMPONENT_ROOT", "CA_WSL_DISTRO", "CA_CHROME", "CA_DEVENV", "CA_DEVENV_MEMORY", "CA_DEVENV_DRY_RUN")
# Applied inside the container unless the host sets them; sized for Docker Desktop's default 8 GB VM.
CONTAINER_DEFAULTS = {"CA_HA_WORKERS": "2", "CA_UNIT_WORKERS": "2"}

# Runs inside the container for --snapshot. The user's command arrives as "$@" (never interpolated into the script).
SNAPSHOT_SCRIPT = r"""
set -euo pipefail
cd /src
git ls-files -co --exclude-standard -z | sort -z -u > /tmp/ca-new.lst
# A fresh copy every run, like a CI checkout: stale ignored files (caches, reports) must not leak into the next run.
# The venv volumes and the .git mount point stay.
find /work -mindepth 1 -maxdepth 1 ! -name '.venv-test' ! -name '.venv-test-ha' ! -name '.git' -exec rm -rf -- {} +
tar --null --ignore-failed-read -T /tmp/ca-new.lst -cf - 2>/dev/null | tar -xf - -C /work
# Linux-run scripts must be LF; a Windows working copy may still hold CRLF until renormalized (.gitattributes)
grep -z '\.sh$' /tmp/ca-new.lst | (cd /work && xargs -0 -r sed -i 's/\r$//') || true
cd /work
set +e
"$@"
rc=$?
set -e
mkdir -p /out
for p in reports .coverage .coverage.*; do
    if [ -e "$p" ]; then cp -a "$p" /out/ || true; fi
done
exit "$rc"
"""


class DevenvError(Exception):
    """A problem the user can fix (bad path, missing docker, ...); printed without a traceback."""


# ----------------------------------------------------------------------------------------------------------------
# Pure helpers (unit tested in tests/test_devenv_1974.py)
# ----------------------------------------------------------------------------------------------------------------


def parse_versions(text: str) -> dict[str, str]:
    """KEY=VALUE lines of versions.conf (``#`` comments and blank lines ignored)."""
    out: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        if not sep or not key.strip():
            raise DevenvError(f"bad line in versions.conf: {raw!r}")
        out[key.strip()] = value.strip()
    return out


def build_args(versions: dict[str, str], python_version: str) -> list[str]:
    """``--build-arg`` argv for docker build: every pin plus PYTHON_VERSION from ``.python-version``."""
    args: list[str] = []
    for key, value in {**versions, "PYTHON_VERSION": python_version}.items():
        args += ["--build-arg", f"{key}={value}"]
    return args


def image_tag(files: dict[str, bytes]) -> str:
    """Content-addressed tag: any change to the Dockerfile, pins or scripts yields a new image."""
    digest = hashlib.sha256()
    for name in sorted(files):
        digest.update(name.encode() + b"\0" + files[name].replace(b"\r\n", b"\n") + b"\0")
    return f"{IMAGE_REPO}:{digest.hexdigest()[:12]}"


def repo_id(repo: Path) -> str:
    """Short stable id of a checkout path; keys that checkout's venv/snapshot volumes."""
    norm = os.path.normcase(str(repo.resolve()))
    return hashlib.sha1(norm.encode()).hexdigest()[:10]  # noqa: S324 - an id, not security


def volume_names(repo: Path) -> dict[str, str]:
    rid = repo_id(repo)
    return {
        "cache": f"{VOLUME_PREFIX}cache",
        ".venv-test": f"{VOLUME_PREFIX}{rid}-venv-test",
        ".venv-test-ha": f"{VOLUME_PREFIX}{rid}-venv-test-ha",
        "snapshot": f"{VOLUME_PREFIX}{rid}-snapshot",
    }


def passthrough_env(environ: dict[str, str]) -> list[str]:
    """Names of host variables to forward: ``CA_*``, ``TZ`` and a few CI-like knobs. Nothing else."""
    names = []
    for name in sorted(environ):
        if name in ENV_DENY:
            continue
        if name in ENV_ALLOW_NAMES or name.startswith(ENV_ALLOW_PREFIXES):
            names.append(name)
    return names


def parse_gitdir_pointer(text: str) -> str | None:
    """The path in a ``.git`` file (``gitdir: <path>``), or None when the text is not a gitdir pointer."""
    first = text.splitlines()[0].strip() if text.strip() else ""
    if not first.startswith("gitdir:"):
        return None
    return first[len("gitdir:") :].strip() or None


@dataclass(frozen=True)
class GitLayout:
    """Where the checkout's git data lives on the host, and how the container sees it."""

    kind: str  # "main" | "worktree"
    host_git: Path  # main: the .git directory; worktree: the common git directory (<main>/.git)
    worktree_name: str | None  # worktree: the <name> under <common>/worktrees/

    def container_git_dir(self) -> str | None:
        """A worktree's git directory inside the container (None for a main checkout, whose ``.git`` is a directory)."""
        if self.kind == "worktree":
            return f"{GIT_COMMON}/worktrees/{self.worktree_name}"
        return None


def git_layout(repo: Path) -> GitLayout:
    """Classify ``repo``: a main checkout (``.git`` directory) or a linked worktree (``.git`` file)."""
    dotgit = repo / ".git"
    if dotgit.is_dir():
        return GitLayout("main", dotgit, None)
    if not dotgit.is_file():
        raise DevenvError(f"{repo} is not a git checkout (no .git)")
    pointer = parse_gitdir_pointer(dotgit.read_text(encoding="utf-8", errors="replace"))
    if pointer is None:
        raise DevenvError(f"{dotgit} is not a gitdir pointer")
    # Host-native path of the worktree's own git dir; git on Windows writes C:/... which pathlib reads fine there. A
    # relative pointer (worktree.useRelativePaths) is relative to the checkout.
    wt_dir = Path(pointer)
    if not wt_dir.is_absolute():
        wt_dir = (repo / wt_dir).resolve()
    if wt_dir.parent.name != "worktrees":
        raise DevenvError(f"unexpected worktree gitdir {wt_dir} (expected <common>/worktrees/<name>)")
    common = wt_dir.parent.parent
    if not (common / "worktrees" / wt_dir.name).is_dir():
        raise DevenvError(f"worktree git directory not found: {wt_dir}")
    return GitLayout("worktree", common, wt_dir.name)


def _check_path(path: Path | str) -> str:
    """A path safe to place in a ``--mount`` spec (commas and newlines would add mount options)."""
    text = str(path)
    if "," in text or "\n" in text or "\r" in text or "\0" in text:
        raise DevenvError(f"path contains a character that cannot be mounted (comma/newline): {text!r}")
    return text


def bind(source: Path | str, target: str, *, readonly: bool = False) -> list[str]:
    spec = f"type=bind,source={_check_path(source)},target={target}" + (",readonly" if readonly else "")
    return ["--mount", spec]


def volume(name: str, target: str) -> list[str]:
    return ["--mount", f"type=volume,source={name},target={target}"]


def gitconfig_text(host_autocrlf: str | None) -> str:
    """Contents of the container's ``~/.gitconfig`` (a generated file mounted read-only; no host file is edited).

    ``safe.directory`` because the mounts are owned by another uid; ``core.filemode=false`` because bind mounts report
    every file as executable; ``core.autocrlf`` mirrors the host so ``git status`` agrees with the host's. It is a
    normal global config, not ``GIT_*`` environment variables: git processes the tests start in their own temporary
    repositories must not inherit a ``GIT_DIR`` that points at the real one (Issue #1974).
    """
    lines = ["[safe]", "\tdirectory = *", "[core]", "\tfilemode = false"]
    if host_autocrlf:
        lines.append(f"\tautocrlf = {host_autocrlf}")
    return "\n".join(lines) + "\n"


def git_pointer_text(layout: GitLayout) -> str | None:
    """The ``.git`` file a worktree needs in the container (None for a main checkout, whose ``.git`` is a directory).

    It is mounted over ``/work/.git`` so ``/work`` looks like an ordinary linked worktree and every tool (git, ruff,
    pre-commit) finds the repository, and its ``.gitignore``, by walking up from the working directory.
    """
    git_dir = layout.container_git_dir()
    return f"gitdir: {git_dir}\n" if git_dir else None


@dataclass(frozen=True)
class RunPlan:
    repo: Path
    image: str
    layout: GitLayout
    command: list[str]
    snapshot: bool
    tty: bool
    interactive: bool
    environ: dict[str, str]
    host_autocrlf: str | None
    existing_secret_files: tuple[str, ...]
    empty_file: Path | None  # host file used to mask secret files
    memory: str = DEFAULT_MEMORY
    git_pointer: Path | None = None  # generated .git file for a worktree
    gitconfig: Path | None = None  # generated ~/.gitconfig


def run_argv(plan: RunPlan) -> list[str]:
    """The full ``docker run`` argv for a plan (no shell involved anywhere)."""
    vols = volume_names(plan.repo)
    argv = ["docker", "run", "--rm", "--init", "--user", "dev", "--label", LABEL]
    argv += ["--memory", plan.memory, "--memory-swap", plan.memory]
    if plan.interactive:
        argv.append("-i")
    if plan.tty:
        argv.append("-t")
    if plan.snapshot:
        argv += volume(vols["snapshot"], WORK)
        argv += bind(plan.repo, SRC, readonly=True)
        argv += bind(plan.repo / SNAPSHOT_OUT_DIR, OUT)
    else:
        argv += bind(plan.repo, WORK)
    for name in VENV_DIRS:
        argv += volume(vols[name], f"{WORK}/{name}")
    argv += volume(vols["cache"], f"{CONTAINER_HOME}/.cache")
    # Git data, read-only, so that /work (and /src in snapshot mode) has a real .git entry like any checkout.
    trees = [WORK, SRC] if plan.snapshot else [WORK]
    if plan.layout.kind == "main":
        for tree in trees:
            argv += bind(plan.layout.host_git, f"{tree}/.git", readonly=True)
    else:
        if plan.git_pointer is None:
            raise DevenvError("a worktree needs its generated .git file (git_pointer)")
        argv += bind(plan.layout.host_git, GIT_COMMON, readonly=True)
        for tree in trees:
            argv += bind(plan.git_pointer, f"{tree}/.git", readonly=True)
    if plan.gitconfig is not None:
        argv += bind(plan.gitconfig, f"{CONTAINER_HOME}/.gitconfig", readonly=True)
    argv += ["-e", "GIT_OPTIONAL_LOCKS=0"]
    if plan.empty_file is not None:
        # The host checkout is bind-mounted at /work (bind mode) or /src (snapshot mode); mask its secrets either way.
        # The snapshot copy itself never holds them (ignored files are not copied).
        host_tree = SRC if plan.snapshot else WORK
        for rel in plan.existing_secret_files:
            argv += bind(plan.empty_file, f"{host_tree}/{rel}", readonly=True)
    forwarded = passthrough_env(plan.environ)
    for name in forwarded:
        argv += ["-e", name]
    for name, value in CONTAINER_DEFAULTS.items():
        if name not in forwarded:
            argv += ["-e", f"{name}={value}"]
    argv += ["-w", WORK, plan.image]
    if plan.snapshot:
        argv += ["bash", "-c", SNAPSHOT_SCRIPT, "ca-devenv-snapshot", *plan.command]
    else:
        argv += plan.command
    return argv


# ----------------------------------------------------------------------------------------------------------------
# Docker plumbing
# ----------------------------------------------------------------------------------------------------------------


def _docker(*args: str, capture: bool = False, check: bool = True) -> subprocess.CompletedProcess[str]:
    exe = shutil.which("docker")
    if exe is None:
        raise DevenvError("docker is not installed or not on PATH (install Docker Desktop and start it)")
    return subprocess.run([exe, *args], capture_output=capture, text=True, check=check)


def _repo_files(repo: Path) -> dict[str, bytes]:
    ctx = repo / DEVENV_DIR
    files = {p.name: p.read_bytes() for p in sorted(ctx.iterdir()) if p.is_file() and p.name != ".dockerignore"}
    files[".python-version"] = (repo / ".python-version").read_bytes()
    return files


def _python_version(repo: Path) -> str:
    return (repo / ".python-version").read_text(encoding="utf-8").strip()


def build(repo: Path, *, no_cache: bool = False) -> str:
    """Build (or rebuild) the image from ``dev_tools/devenv`` only; returns its tag."""
    ctx = repo / DEVENV_DIR
    versions = parse_versions((ctx / "versions.conf").read_text(encoding="utf-8"))
    tag = image_tag(_repo_files(repo))
    argv = ["build", "--progress=plain", "--label", LABEL, "-t", tag, "-t", f"{IMAGE_REPO}:latest"]
    argv += build_args(versions, _python_version(repo))
    if no_cache:
        argv.append("--no-cache")
    argv.append(str(ctx))
    print(f"+ docker {' '.join(argv)}", flush=True)
    _docker(*argv)
    return tag


def ensure_image(tool: Path) -> str:
    """The image is always built from the checkout that holds this script (``tool``), whatever ``--repo`` mounts."""
    tag = image_tag(_repo_files(tool))
    probe = _docker("image", "inspect", tag, capture=True, check=False)
    if probe.returncode != 0:
        print(f"Image {tag} not found; building it (first run takes a few minutes).", flush=True)
        build(tool)
    return tag


def ensure_volumes(repo: Path, image: str, *, snapshot: bool) -> None:
    """Create the volumes with a label, and hand new venv/snapshot volumes to the non-root user."""
    names = volume_names(repo)
    wanted = [names["cache"], *(names[v] for v in VENV_DIRS)] + ([names["snapshot"]] if snapshot else [])
    for name in wanted:
        if _docker("volume", "inspect", name, capture=True, check=False).returncode == 0:
            continue
        _docker("volume", "create", "--label", LABEL, name, capture=True)
        # A new empty volume is root-owned unless it shadows a directory of the image (only the cache does).
        _docker(
            "run", "--rm", "--user", "root", "--label", LABEL, "--entrypoint", "chown",
            "--mount", f"type=volume,source={name},target=/v", image, "dev:dev", "/v",
            capture=True,
        )  # fmt: skip


def _host_autocrlf(repo: Path) -> str | None:
    git = shutil.which("git")
    if git is None:
        return None
    res = subprocess.run([git, "-C", str(repo), "config", "--get", "core.autocrlf"], capture_output=True, text=True)
    return res.stdout.strip() or None


def make_plan(
    repo: Path, command: list[str], *, snapshot: bool, image: str, scratch: Path, memory: str = DEFAULT_MEMORY
) -> RunPlan:
    empty = scratch / "empty"
    empty.write_bytes(b"")
    layout = git_layout(repo)
    autocrlf = _host_autocrlf(repo)
    cfg = scratch / "gitconfig"
    cfg.write_text(gitconfig_text(autocrlf), encoding="utf-8", newline="\n")
    pointer = None
    if (ptext := git_pointer_text(layout)) is not None:
        pointer = scratch / "dotgit"
        pointer.write_text(ptext, encoding="utf-8", newline="\n")
    secrets = tuple(rel for rel in SECRET_FILES if (repo / rel).is_file())
    interactive = sys.stdin.isatty()
    return RunPlan(
        repo=repo,
        image=image,
        layout=layout,
        command=command,
        snapshot=snapshot,
        tty=interactive and sys.stdout.isatty(),
        interactive=interactive,
        environ=dict(os.environ),
        host_autocrlf=autocrlf,
        existing_secret_files=secrets,
        empty_file=empty,
        memory=memory,
        git_pointer=pointer,
        gitconfig=cfg,
    )


def run(repo: Path, command: list[str], *, snapshot: bool, memory: str = DEFAULT_MEMORY) -> int:
    image = ensure_image(SCRIPT_REPO)
    ensure_volumes(repo, image, snapshot=snapshot)
    if snapshot:
        (repo / SNAPSHOT_OUT_DIR).mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="ca-devenv-") as scratch:
        argv = run_argv(make_plan(repo, command, snapshot=snapshot, image=image, scratch=Path(scratch), memory=memory))
        if os.environ.get("CA_DEVENV_DRY_RUN"):
            print(" ".join(argv))
            return 0
        exe = shutil.which("docker")
        if exe is None:
            raise DevenvError("docker is not installed or not on PATH")
        return subprocess.run([exe, *argv[1:]], check=False).returncode


def clean(repo: Path, *, everything: bool, yes: bool) -> int:
    """Remove only what this tool created (label ``ca.devenv=1`` AND a ``ca-devenv`` name); needs ``--yes``."""
    names = volume_names(repo)
    own = {names[".venv-test"], names[".venv-test-ha"], names["snapshot"]}
    listed = _docker("volume", "ls", "-q", "--filter", f"label={LABEL}", capture=True).stdout.split()
    volumes = [v for v in listed if v.startswith(VOLUME_PREFIX) and (everything or v in own)]
    images: list[str] = []
    if everything:
        out = _docker("image", "ls", "--filter", f"label={LABEL}", "--format", "{{.Repository}}:{{.Tag}}", capture=True)
        images = [i for i in out.stdout.split() if i.startswith(f"{IMAGE_REPO}:")]
    if not volumes and not images:
        print("Nothing to remove.")
        return 0
    print("Would remove:" if not yes else "Removing:")
    for item in [*volumes, *images]:
        print(f"  {item}")
    if not yes:
        print("Re-run with --yes to remove them.")
        return 0
    if volumes:
        _docker("volume", "rm", *volumes)
    if images:
        _docker("image", "rm", *images)
    return 0


# ----------------------------------------------------------------------------------------------------------------
# CLI
# ----------------------------------------------------------------------------------------------------------------


def _default_memory() -> str:
    return os.environ.get("CA_DEVENV_MEMORY", "").strip() or DEFAULT_MEMORY


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="devenv.py", description=__doc__.split("\n\n")[0])
    p.add_argument(
        "--repo",
        type=Path,
        default=SCRIPT_REPO,
        help="checkout or worktree to mount (default: this one); the image always comes from this script's checkout",
    )
    sub = p.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build", help="build the dev image")
    b.add_argument("--no-cache", action="store_true")
    s = sub.add_parser("shell", help="interactive bash in the container")
    s.add_argument("--snapshot", action="store_true", help="run on a copy of the tree in a volume")
    s.add_argument("--memory", default=_default_memory(), help="container memory cap (default 4g)")
    r = sub.add_parser("run", help="run a command: run [--bind] -- <command...>")
    mode = r.add_mutually_exclusive_group()
    mode.add_argument(
        "--bind", dest="snapshot", action="store_false", help="run on the live checkout (faster start, not CI-like)"
    )
    mode.add_argument(
        "--snapshot", dest="snapshot", action="store_true", help="run on a fresh copy of the tree (the default)"
    )
    r.set_defaults(snapshot=True)
    r.add_argument("--memory", default=_default_memory(), help="container memory cap (default 4g)")
    c = sub.add_parser("clean", help="remove ca-devenv volumes (and images with --all)")
    c.add_argument("--all", action="store_true", help="every checkout's volumes, the cache and the images")
    c.add_argument("--yes", action="store_true", help="actually remove (otherwise only list)")
    return p


def main(argv: list[str]) -> int:
    command: list[str] = []
    if "--" in argv:
        i = argv.index("--")
        argv, command = argv[:i], argv[i + 1 :]
    args = _parser().parse_args(argv)
    repo = args.repo.resolve()
    try:
        if args.cmd == "build":
            build(SCRIPT_REPO, no_cache=args.no_cache)
            return 0
        if args.cmd == "clean":
            return clean(repo, everything=args.all, yes=args.yes)
        if args.cmd == "shell":
            return run(repo, ["bash"], snapshot=args.snapshot, memory=args.memory)
        if not command:
            raise DevenvError("run needs a command after --, e.g. run -- python scripts/test.py unit")
        return run(repo, command, snapshot=args.snapshot, memory=args.memory)
    except DevenvError as exc:
        print(f"devenv: {exc}", file=sys.stderr)
        return 2
    except subprocess.CalledProcessError as exc:
        print(f"devenv: docker failed (exit {exc.returncode}): {exc.stderr or ''}".rstrip(), file=sys.stderr)
        return exc.returncode or 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
