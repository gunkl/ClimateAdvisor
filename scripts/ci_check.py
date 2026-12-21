"""``python scripts/test.py check``: every check the pull-request gate runs, in one command (Issue #1971).

The list of checks is ``scripts/ci_checks.toml``; ``tests/test_ci_checks_manifest_1971.py`` fails when it and
``.github/workflows/validate.yml`` disagree. This module only reads that manifest and runs it. Standard library only.

    python scripts/test.py check                      # everything, like CI
    python scripts/test.py check --list               # the steps, and which tools each one still lacks here
    python scripts/test.py check --only lint,unit     # a subset (it says so)
    python scripts/test.py check --changed            # fast steps, unit tests on the files you changed (a subset)
    python scripts/test.py check --tier unit -- -k hot -x   # one tier, your own pytest arguments (a subset)

A step whose tool is missing FAILS with an install hint; it is never skipped silently.
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
MANIFEST = Path(__file__).resolve().parent / "ci_checks.toml"
LOG_DIR = REPO / "reports" / "check"

SUBSET_BANNER = "SUBSET RUN — not equivalent to CI"
# What --changed runs when --only does not say otherwise: the quick checks plus the unit tests you touched.
CHANGED_DEFAULT_STEPS = ("validate", "ruff-check", "ruff-format", "unit")
TAIL_LINES = 40

# On Windows the real-HA tier, the browser checks and gitleaks are easier in the Linux dev container.
CONTAINER_HINT = (
    "\n  Or run the whole check in the Linux dev container: py -3 scripts/devenv.py run -- python scripts/test.py check"
)

INSTALL_HINTS = {
    "uv": "python -m pip install --user uv   (Windows: or winget install --id=astral-sh.uv -e; "
    "Linux/macOS: curl -LsSf https://astral.sh/uv/install.sh | sh)",
    "node": "install Node.js {node} (https://nodejs.org/ or `nvm install {node}`); CI pins it for the i18n ICU data",
    "npm": "install Node.js {node}, which includes npm (https://nodejs.org/)",
    "gitleaks": "install gitleaks v{gitleaks} (https://github.com/gitleaks/gitleaks/releases/tag/v{gitleaks}; "
    "Windows: scoop install gitleaks or choco install gitleaks; macOS: brew install gitleaks)",
    "chrome": "install Google Chrome or Chromium, or point CA_CHROME at the browser binary",
    "git": "install git (https://git-scm.com/)",
}


@dataclass
class Step:
    name: str
    commands: list[list[str]]
    ci_job: str = ""
    ci_contains: list[str] = field(default_factory=list)
    local_only: bool = False
    reason: str = ""
    setup: list[list[str]] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    requires: list[str] = field(default_factory=list)
    venv: str = ""
    pytest: bool = False
    full_suite_only: bool = False
    needs_data: list[str] = field(default_factory=list)


@dataclass
class Manifest:
    tools: dict[str, str]
    steps: list[Step]


def load_manifest(path: Path = MANIFEST) -> Manifest:
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    steps = [Step(**entry) for entry in raw.get("step", [])]
    names = [s.name for s in steps]
    if len(set(names)) != len(names):
        raise ValueError(f"{path.name}: duplicate step names")
    return Manifest(tools=dict(raw.get("tools", {})), steps=steps)


# ---------------------------------------------------------------------------------------------------------------------
# Options and selection (pure: unit tested without running anything)
# ---------------------------------------------------------------------------------------------------------------------


@dataclass
class Options:
    only: list[str] = field(default_factory=list)
    skip: list[str] = field(default_factory=list)
    list_only: bool = False
    changed: bool = False
    tier: str = ""
    fail_fast: bool = False
    verbose: bool = False
    base: str = "origin/main"
    pytest_args: list[str] = field(default_factory=list)


def _names(values: list[str]) -> list[str]:
    return [n.strip() for chunk in values for n in chunk.split(",") if n.strip()]


def parse_args(argv: list[str]) -> Options:
    """Parse what follows ``check``. Everything after ``--`` goes to pytest."""
    pytest_args: list[str] = []
    if "--" in argv:
        cut = argv.index("--")
        argv, pytest_args = argv[:cut], argv[cut + 1 :]
    ap = argparse.ArgumentParser(prog="scripts/test.py check", description="Run what the CI pull-request gate runs.")
    ap.add_argument("--only", action="append", default=[], metavar="STEP[,STEP]", help="run just these steps")
    ap.add_argument("--skip", action="append", default=[], metavar="STEP[,STEP]", help="run all but these steps")
    ap.add_argument("--list", dest="list_only", action="store_true", help="list the steps and what each needs")
    ap.add_argument("--changed", action="store_true", help="quick steps, unit tests only for the files you changed")
    ap.add_argument("--tier", choices=("unit", "ha"), default="", help="run just that test tier")
    ap.add_argument("--fail-fast", action="store_true", help="stop at the first failing step")
    ap.add_argument("-v", "--verbose", action="store_true", help="show each step's output as it runs")
    ap.add_argument("--base", default="origin/main", help="base ref for the isolated, typing and --changed steps")
    ns = ap.parse_args(argv)
    return Options(
        only=_names(ns.only),
        skip=_names(ns.skip),
        list_only=ns.list_only,
        changed=ns.changed,
        tier=ns.tier,
        fail_fast=ns.fail_fast,
        verbose=ns.verbose,
        base=ns.base,
        pytest_args=pytest_args,
    )


@dataclass
class Plan:
    steps: list[Step]
    subset: bool
    partial_tests: bool  # unit/ha run on part of the suite: no coverage flags, no coverage step
    dropped: list[tuple[str, str]]  # (step, why) left out of this run, shown to the user
    notes: list[str]


def select_steps(manifest: Manifest, opts: Options) -> Plan:
    """Turn the options into the steps to run. Raises ValueError (message for the user) on a bad combination."""
    by_name = {s.name: s for s in manifest.steps}
    jobs = {s.ci_job for s in manifest.steps if s.ci_job}

    def expand(names: list[str]) -> list[str]:
        """A step name, or a CI job name (``lint``) standing for all of that job's steps."""
        out: list[str] = []
        for name in names:
            if name in by_name:
                out.append(name)
            elif name in jobs:
                out.extend(s.name for s in manifest.steps if s.ci_job == name)
            else:
                raise ValueError(
                    f"unknown step {name!r}; steps: {', '.join(by_name)}; CI jobs: {', '.join(sorted(jobs))}"
                )
        return out

    opts = Options(**{**opts.__dict__, "only": expand(opts.only), "skip": expand(opts.skip)})
    partial = bool(opts.changed or opts.tier or opts.pytest_args)
    only = list(opts.only)
    if not only:
        if opts.tier:
            only = [opts.tier]
        elif opts.changed:
            only = list(CHANGED_DEFAULT_STEPS)
        elif opts.pytest_args:
            raise ValueError("pytest arguments after -- need --tier unit|ha or --only <step> to say where they go")
    elif opts.tier and opts.tier not in only:
        raise ValueError(f"--tier {opts.tier} contradicts --only {','.join(only)}")
    chosen = [s for s in manifest.steps if (not only or s.name in only) and s.name not in opts.skip]
    if opts.pytest_args and not any(s.pytest for s in chosen):
        raise ValueError("pytest arguments after -- need a pytest step (unit or ha) in the run")
    dropped: list[tuple[str, str]] = []
    notes: list[str] = []
    if partial:
        kept = []
        for s in chosen:
            if s.full_suite_only:
                dropped.append((s.name, "needs the whole unit and ha suites, which this run does not cover"))
            else:
                kept.append(s)
        chosen = kept
    if not chosen:
        raise ValueError("no steps selected")
    if opts.changed and opts.tier == "" and "ha" in only:
        notes.append("--changed selects tests_ha files for the ha step too")
    subset = bool(opts.only or opts.skip or partial)
    return Plan(steps=chosen, subset=subset, partial_tests=partial, dropped=dropped, notes=notes)


def strip_coverage(argv: list[str]) -> list[str]:
    return [a for a in argv if not a.startswith("--cov")]


def pytest_command(step: Step, argv: list[str], plan: Plan, opts: Options, changed_targets: list[str]) -> list[str]:
    """The argv of a pytest step, adjusted for a partial run (no coverage, your targets and arguments)."""
    if not plan.partial_tests or not step.pytest:
        return argv
    return [*strip_coverage(argv), *changed_targets, *opts.pytest_args]


# ---------------------------------------------------------------------------------------------------------------------
# Changed files
# ---------------------------------------------------------------------------------------------------------------------


def _load_isolated():
    spec = importlib.util.spec_from_file_location(
        "ca_test_changed_isolated", Path(__file__).with_name("test_changed_isolated.py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _git_lines(args: list[str]) -> list[str]:
    proc = subprocess.run(["git", *args], cwd=REPO, capture_output=True, text=True, check=False)
    return [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()] if proc.returncode == 0 else []


def changed_targets(tier: str, base: str) -> list[str]:
    """Test files for ``tier`` that changed against ``base``, in the working tree, or are untracked (existing only).

    Committed changes use ``test_changed_isolated.changed_test_files`` (the CI isolation guard's own logic). A changed
    ``custom_components/climate_advisor/<m>.py`` also selects ``tests/test_<m>.py`` when that file exists.
    """
    directory = "tests_ha" if tier == "ha" else "tests"
    found: set[str] = set()
    if tier != "ha":
        found.update(_load_isolated().changed_test_files(base) or [])
    else:
        found.update(_git_lines(["diff", "--name-only", "--diff-filter=d", f"{base}...HEAD", "--", f"{directory}/"]))
    found.update(_git_lines(["diff", "--name-only", "--diff-filter=d", "HEAD", "--"]))
    found.update(_git_lines(["ls-files", "--others", "--exclude-standard"]))
    committed_src = _git_lines(["diff", "--name-only", "--diff-filter=d", f"{base}...HEAD", "--", "custom_components/"])
    for path in [*found, *committed_src]:
        p = Path(path)
        if p.parts[:2] == ("custom_components", "climate_advisor") and p.suffix == ".py":
            found.add(f"{directory}/test_{p.stem}.py")
    return sorted(
        f for f in found if f.startswith(f"{directory}/") and Path(f).name.startswith("test_") and (REPO / f).is_file()
    )


# ---------------------------------------------------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------------------------------------------------


@dataclass
class Env:
    """Everything that touches the machine, injectable for tests."""

    uv: Callable[[], list[str] | None]
    which: Callable[[str], str | None] = shutil.which
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run
    environ: dict[str, str] = field(default_factory=lambda: dict(os.environ))
    osname: str = os.name


def find_chrome(env: Env) -> str | None:
    override = env.environ.get("CA_CHROME", "").strip()
    if override:
        return override if Path(override).is_file() else env.which(override)
    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "chrome"):
        if found := env.which(name):
            return found
    candidates = [
        Path(env.environ.get(var, "")) / rel
        for var in ("ProgramFiles", "ProgramFiles(x86)", "LocalAppData")
        for rel in ("Google/Chrome/Application/chrome.exe",)
        if env.environ.get(var)
    ]
    candidates.append(Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"))
    return next((str(c) for c in candidates if c.is_file()), None)


def tool_problems(step: Step, manifest: Manifest, env: Env) -> list[str]:
    """One actionable line per missing tool the step needs (empty when it can run)."""
    problems = []
    for tool in step.requires:
        present = {
            "uv": lambda: env.uv() is not None,
            "chrome": lambda: find_chrome(env) is not None,
        }.get(tool, lambda t=tool: env.which(t) is not None)()
        if not present:
            hint = INSTALL_HINTS.get(tool, f"install {tool}").format(**manifest.tools)
            problems.append(f"{tool} not found. Install: {hint}{CONTAINER_HINT if env.osname == 'nt' else ''}")
    return problems


def version_warnings(step: Step, manifest: Manifest, env: Env) -> list[str]:
    """Warn (never fail) when node or gitleaks differ from the version CI pins."""
    warnings = []
    for tool, flag in (("node", "--version"), ("gitleaks", "version")):
        if tool not in step.requires or not (exe := env.which(tool)):
            continue
        out = env.run([exe, flag], capture_output=True, text=True, check=False).stdout.strip().lstrip("v")
        pinned = manifest.tools.get(tool, "")
        if pinned and out and out != pinned:
            warnings.append(f"warning: {tool} {out} here, CI uses {pinned}; results can differ")
    return warnings


# ---------------------------------------------------------------------------------------------------------------------
# Running
# ---------------------------------------------------------------------------------------------------------------------


def pw_prefix() -> Path:
    return Path(tempfile.gettempdir()) / "climate-advisor-playwright-core"


def placeholders(opts: Options, env: Env) -> dict[str, str]:
    return {
        "py": sys.executable,
        "base": opts.base,
        "chrome": find_chrome(env) or "",
        "pw_prefix": str(pw_prefix()),
        "pw_modules": str(pw_prefix() / "node_modules"),
    }


def resolve_argv(argv: list[str], values: dict[str, str], env: Env) -> list[str]:
    """Fill the placeholders of one manifest command; ``{uv}`` expands to the uv command prefix."""
    out: list[str] = []
    for token in argv:
        if token == "{uv}":
            out.extend(env.uv() or ["uv"])
            continue
        for key, value in values.items():
            token = token.replace("{" + key + "}", value)
        out.append(token)
    if out and not os.path.isabs(out[0]) and (exe := env.which(out[0])):
        out[0] = exe
    return out


def step_environment(step: Step, values: dict[str, str], env: Env) -> dict[str, str]:
    merged = dict(env.environ)
    if step.venv:
        merged["UV_PROJECT_ENVIRONMENT"] = str(REPO / step.venv)
    for key, value in step.env.items():
        for name, val in values.items():
            value = value.replace("{" + name + "}", val)
        merged[key] = value
    if env.osname == "nt" and "COVERAGE_FILE" in step.env:
        # The real-HA tier runs inside WSL on Windows; WSLENV carries the variable across.
        merged["WSLENV"] = ":".join(p for p in (merged.get("WSLENV", ""), "COVERAGE_FILE") if p)
    return merged


@dataclass
class Result:
    name: str
    ok: bool
    seconds: float
    detail: str = ""
    log: Path | None = None


def _tail(text: str, n: int = TAIL_LINES) -> str:
    return "\n".join(text.splitlines()[-n:])


def run_step(
    step: Step, plan: Plan, opts: Options, manifest: Manifest, env: Env, targets: list[str], out: Callable[[str], None]
) -> Result:
    start = time.monotonic()
    problems = tool_problems(step, manifest, env)
    if problems:
        return Result(step.name, False, 0.0, "\n".join(problems))
    for warning in version_warnings(step, manifest, env):
        out(f"    {warning}")
    for data in step.needs_data:
        path = REPO / data
        if not path.is_file():
            return Result(
                step.name,
                False,
                0.0,
                f"{data} is missing: the unit and ha steps write it. Run them first (a whole `check` does).",
            )
    if step.pytest and plan.partial_tests and step.name in ("unit", "ha") and not targets and opts.changed:
        return Result(step.name, True, 0.0, "no changed test files, nothing to run")
    values = placeholders(opts, env)
    merged = step_environment(step, values, env)
    if plan.partial_tests and step.pytest:
        merged.pop("COVERAGE_FILE", None)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_path = LOG_DIR / f"{step.name}.log"
    pieces: list[str] = []
    setup = list(step.setup)
    if step.name == "browser-node" and (pw_prefix() / "node_modules" / "playwright-core").is_dir():
        setup = []
    for argv in [*setup, *step.commands]:
        cmd = resolve_argv(argv, values, env)
        if step in plan.steps and argv in step.commands:
            cmd = pytest_command(step, cmd, plan, opts, targets)
        pieces.append(f"$ {' '.join(cmd)}\n")
        try:
            if opts.verbose:
                proc = env.run(cmd, cwd=REPO, env=merged, check=False)
                text = ""
            else:
                proc = env.run(
                    cmd,
                    cwd=REPO,
                    env=merged,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    errors="replace",
                    check=False,
                )
                text = proc.stdout or ""
        except OSError as exc:
            pieces.append(f"could not start: {exc}\n")
            log_path.write_text("".join(pieces), encoding="utf-8")
            return Result(step.name, False, time.monotonic() - start, f"could not start {cmd[0]}: {exc}", log_path)
        pieces.append(text)
        if proc.returncode != 0:
            log_path.write_text("".join(pieces), encoding="utf-8")
            detail = (
                f"exit {proc.returncode} from: {' '.join(cmd)}\n{_tail(text)}" if text else f"exit {proc.returncode}"
            )
            return Result(step.name, False, time.monotonic() - start, detail, log_path)
    log_path.write_text("".join(pieces), encoding="utf-8")
    return Result(step.name, True, time.monotonic() - start, "", log_path)


def list_steps(manifest: Manifest, env: Env, out: Callable[[str], None]) -> None:
    out(f"{'step':<20} {'CI job':<13} {'tools here':<28} commands")
    for s in manifest.steps:
        problems = tool_problems(s, manifest, env)
        missing = ", ".join(p.split(" not found")[0] for p in problems)
        state = f"missing: {missing}" if problems else "ready"
        job = s.ci_job or "(local only)"
        out(f"{s.name:<20} {job:<13} {state:<28} {len(s.commands)}")
    out("")
    out("Order above is the order `check` runs them. Subsets: --only/--skip/--tier/--changed (not equivalent to CI).")


def run_check(argv: list[str], uv_cmd: Callable[[], list[str] | None], env: Env | None = None, out=None) -> int:
    """Entry point for ``scripts/test.py check``. Returns the process exit code."""
    env = env or Env(uv=uv_cmd)
    out = out or (lambda message: print(message, flush=True))
    try:
        opts = parse_args(argv)
        manifest = load_manifest()
        if opts.list_only:
            list_steps(manifest, env, out)
            return 0
        plan = select_steps(manifest, opts)
    except SystemExit as exc:
        return int(exc.code or 0) if isinstance(exc.code, int) else 2
    except ValueError as exc:
        out(f"check: {exc}")
        return 2

    if plan.subset:
        out(SUBSET_BANNER)
        out("  Left out or narrowed on purpose; CI and a plain `check` still run everything.")
    for name, why in plan.dropped:
        out(f"  not run: {name} ({why})")
    for note in plan.notes:
        out(f"  note: {note}")

    results: list[Result] = []
    width = max(len(s.name) for s in plan.steps)
    for index, step in enumerate(plan.steps, 1):
        targets: list[str] = []
        if opts.changed and step.pytest:
            targets = changed_targets("ha" if step.name == "ha" else "unit", opts.base)
        if opts.verbose:
            out(f"== [{index}/{len(plan.steps)}] {step.name}")
        result = run_step(step, plan, opts, manifest, env, targets, out)
        results.append(result)
        status = "ok  " if result.ok else "FAIL"
        out(
            f"      {step.name:<{width}} ... {status} {result.seconds:6.1f}s"
            + (f"  ({result.detail})" if result.ok and result.detail else "")
        )
        if not result.ok:
            for line in result.detail.splitlines():
                out(f"        | {line}")
            if result.log:
                out(f"        full log: {result.log}")
            if opts.fail_fast:
                break

    failed = [r.name for r in results if not r.ok]
    out("")
    out(f"{len(results) - len(failed)} of {len(results)} steps passed in {sum(r.seconds for r in results):.0f}s")
    if failed:
        out(f"FAILED: {', '.join(failed)}")
    if plan.subset:
        out(f"{SUBSET_BANNER}: a green subset does not mean the PR gate will pass.")
    return 1 if failed else 0
