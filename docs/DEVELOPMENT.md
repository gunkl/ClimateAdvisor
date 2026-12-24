<!-- Nav: ← [Project Instructions](00-PROJECT-INSTRUCTIONS.md) → [SSH Setup](SSH-SETUP.md) -->

# Development Guide

How to set up a local environment, run the test tiers and the simulator, lint, and get a change through CI.
Test-writing rules (async mocks, stubs, partial instantiation) are in
[claude.md, Testing Requirements](../claude.md#testing-requirements-critical). The release checklist is in
[claude.md, Release Process](../claude.md#release-process-critical--must-follow-this-order). Deploying to a real
Home Assistant is covered in [SSH Setup](SSH-SETUP.md).

## Anchors
| Question | Short answer | → Full answer |
|---|---|---|
| How do I set up the local dev environment without a running Home Assistant? | Install [uv](https://docs.astral.sh/uv/) and run `python scripts/test.py`. uv fetches Python 3.14 (`.python-version`) and the locked dependencies. The `tests/` tier needs no HA: `tools/sim_harness/ha_stubs.py` stubs every `homeassistant.*` module. | [§Setup](DEVELOPMENT.md#setup) |
| How do I run the tests, in parallel, and check coverage? | `python scripts/test.py [unit\|ha\|all] [pytest args]`. `CA_UNIT_SHARDS=4 CA_UNIT_WORKERS=2` (the fastest local unit run) and `CA_HA_SHARDS=4 CA_HA_WORKERS=2` (the recommended local real-HA run: CI's four slices at once) turn on parallel runs (unset means serial). Coverage: `python scripts/test.py unit --cov=custom_components/climate_advisor`. | [§Running Tests](DEVELOPMENT.md#running-tests) |
| How do I run the Linux-only checks (real-HA tier, mutation testing, Node and browser checks, gitleaks) on Windows without WSL? | `python scripts/devenv.py run -- <command>` runs the command in a throwaway Docker container that matches CI (Ubuntu 24.04, pinned uv, Python, Node 22.12.0, gitleaks, Chrome); `build` first. Works from any git worktree; venvs and caches live in `ca-devenv-*` volumes; 4 GB memory cap and 2 workers by default. Issue #1974. | [§Linux dev container](DEVELOPMENT.md#linux-dev-container-issue-1974) |
| How do I run exactly what the CI PR gate runs, or only part of it? | `python scripts/test.py check` (steps in `scripts/ci_checks.toml`; `--list`, `--only`, `--skip`, `--changed`, `--tier`, `--fail-fast`, pytest args after `--`). The pre-push hook runs it in full; a subset prints `SUBSET RUN`. A test compares the manifest with `validate.yml`. | [§Running everything CI runs](DEVELOPMENT.md#running-everything-ci-runs) |
| What linting must pass? | The commands CI runs: `tools/validate.py`, `ruff check .` and `ruff format --check .`, each through `uv run --locked --only-group test`. | [§Linting](DEVELOPMENT.md#linting) |
| Which CI checks must pass to merge to `main`? | Branch protection requires `validate-and-test` and `ha-real` (both in `validate.yml`) and `validate` (Hassfest). | [§CI](DEVELOPMENT.md#ci) |
| How do I run the real-Home-Assistant tier, build the house fixture, prove a test fails without the fix, or update snapshots? | `python scripts/test.py ha` (WSL on Windows). Use the `make_house` fixture in `tests_ha/house/`. `scripts/revert_proof.py` proves an escaped-bug test fails on the pre-fix commit. | [Real-HA tier](DEVELOPMENT.md#real-ha-tier-the-house-markers-revert-proof-snapshots-step-2-issue-1127) |
| How do I test a device that misbehaves (late echo, ignored mode, rounded setpoint, fan that ignores off)? | Use a named device profile: `device_profiles` in a scenario, `apply_to_fake_hass(...)` in a unit test, `build_house(device_profiles=[...])` in real HA. A device-quirk fix must add or extend a profile and a test that uses it; CI checks the `device-quirk` tag (`--tag device-quirk`) in `fix_history.jsonl`. | [Sim harness spec, Device profiles](sim-harness-spec.md#device-profiles-one-name-for-how-a-device-misbehaves-issue-1973) |
| How do I run the simulator and its goldens? | `python tools/simulate.py` drives the real `AutomationEngine` (single-engine harness, #236). Goldens are locked by `MANIFEST.json`, and only `--sign` after human review changes them. | [§Simulator](DEVELOPMENT.md#simulator) |
| How do I test time zones and Celsius, and what do I do when a time-zone or unit bug is found? | Mark the test `@pytest.mark.tz_sensitive` or `unit_sensitive`; PRs run the marked tests in 7 zone/unit combinations (`tz-matrix`), a nightly runs the whole unit tier in 3 and the goldens on a Celsius install. Set `TZ`, `CA_TEST_HA_TZ` and `CA_TEST_TEMP_UNIT=F\|C` to reproduce one locally. Issue #1970. | [§Time zones and units](DEVELOPMENT.md#time-zones-and-units-issue-1970) |
| How do I check that background work cannot freeze Home Assistant? | Classify every new executor job in `tests/test_executor_job_registry_1728.py`. Run the loop-lag test with `python3 scripts/test.py ha tests_ha/test_loop_responsiveness_1728.py -n 0 -s -o log_level=WARNING`. Run `python tools/simulate.py --generate 5 --seeds 1 --perf-report` for the CPU report. Issue #1728. | [§Freeze guards](DEVELOPMENT.md#freeze-guards-issue-1728) |
| What does the nightly run, and how do I hear about a failure? | It runs fresh-seed generated days (P1-P7 in four parallel shards, then P8) and the full real-HA tier. Each seed prints its timing and `peak_rss`. When any job fails, `report-failure` files an issue for that failure (label `nightly-failure`; a repeat of the same failure comments on it), and `nightly-autofix.yml` has Claude diagnose it (it reads only the owner's and the nightly bot's text, #1760) and, when it can show a fix, open a draft PR for review. | [§Nightly](DEVELOPMENT.md#nightly) |
| Where do the README's test badges come from? | `badges.yml` runs both tiers with coverage and JUnit XML once a day (07:37 UTC) and by hand; `tools/badges.py` turns the reports and the real-HA ledger into shields.io endpoint JSON on the `badges` branch. The nightly badge is GitHub's workflow status. Issue #1343. | [§Test badges](DEVELOPMENT.md#test-badges) |
| How do I keep a module's coverage from failing the coverage ratchet? | CI job `coverage` combines both tiers' coverage and fails when a module drops below its floor in `tools/coverage_floors.json` (or a new module is under 95 %). Raise floors with `python tools/coverage_ratchet.py update reports/coverage.json`. Issue #1644. | [§Coverage and typing ratchets](DEVELOPMENT.md#coverage-and-typing-ratchets) |
| How do I pass the strict-typing check? | CI job `typing` runs strict mypy (Home Assistant's settings, `[tool.mypy]`); modules in `.strict-typing` must stay clean, newly clean and new modules must be listed. Run `uv run --locked --only-group test-ha python tools/typing_ratchet.py [--update]`. Issue #1645. | [§Coverage and typing ratchets](DEVELOPMENT.md#coverage-and-typing-ratchets) |
| How do I find out whether the tests would notice a wrong decision in `automation.py` or `classifier.py`, and what do I do about a surviving mutant? | `mutation.yml` runs weekly (Sunday 02:11 UTC): `classifier.py` in full, `automation.py` in 74 fixed slices of at most about 1,000 source lines, 8 a week (every function within 10 weeks, functions changed in the last 7 days first). A *surviving mutant* is a changed decision no test noticed: add the missing assertion, or, only if no input can tell the two apart, waive it in `tools/mutation_waivers.json` with a reason (`tools/mutation_ratchet.py waive`). Report only until `tools/mutation_floors.json` has `"enforce": true`. Linux only; locally `py -3 scripts/devenv.py run -- python tools/mutation_run.py --module classifier`. Issue #1972. | [§Mutation testing](DEVELOPMENT.md#mutation-testing) |
| What must a PR carry besides code? | A version bump in `const.py` and `manifest.json`, a `CHANGELOG.md` entry and a `fix_history.jsonl` entry added with `tools/add_fix_entry.py`. `tests/test_version_sync.py` checks that the two versions match. | [§Before Submitting Changes](DEVELOPMENT.md#before-submitting-changes) |
| What is the correct sequence for adding a new module? | Create the module in `custom_components/climate_advisor/` and a matching `tests/test_<module>.py`. Add any new HA submodule to `_HA_MODULES` in `tools/sim_harness/ha_stubs.py`, then run the full unit tier. | [§Adding a New Module](DEVELOPMENT.md#adding-a-new-module) |

## Prerequisites

- [uv](https://docs.astral.sh/uv/). On Windows: `python -m pip install --user uv` (or `winget install --id=astral-sh.uv -e`).
  On Linux, macOS or WSL: `curl -LsSf https://astral.sh/uv/install.sh | sh`. uv installs the Python in `.python-version`
  (`3.14`). `pyproject.toml` requires `>=3.14.2`, which the pinned HA 2026.10.4 needs.
- Git.
- On Windows only, for the real-HA tier: WSL with an Ubuntu distro that also has uv (`CA_WSL_DISTRO`, default
  `Ubuntu`). Real Home Assistant imports the Unix-only `fcntl`.

## Setup

Dependencies live only in the `test` and `test-ha` dependency groups of `pyproject.toml`, pinned by `uv.lock`. There
are no requirements files. The two groups must never share an environment: the real-HA pytest plugin auto-loads into
any pytest run, while `tests/conftest.py` stubs `homeassistant` for the whole process. `[tool.uv] conflicts` enforces
this, and every command uses `--only-group`. `scripts/test.py` gives each tier its own venv and creates it on the first
run: `.venv-test` and `.venv-test-ha` (on Windows, `~/.cache/climate-advisor/venv-test-ha` inside WSL).

The `test` group includes `orjson` (Issue #1730), as the patched fork `meteorjson[orjson]` that Home Assistant uses since 2026.12.2 (Issue #2062; `import orjson` loads it): the integration's large stores use `store_json.py`, and Home Assistant core pins orjson in production, but the stubbed unit tier and `tools/simulate.py` (which run under `.venv-test`) need it named. An older `.venv-test` without it fails on import; refresh it.

After editing dependencies, run `uv lock` and commit `uv.lock`. CI and `scripts/test.py` both use `--locked`.

## Linux dev container (Issue #1974)

`scripts/devenv.py` (standard library only, `py -3` on Windows) launches a Docker image built from `dev_tools/devenv/`
(only that directory is the build context; nothing from the repo, no credentials, no `~/.ssh` goes in). The image matches
the CI runner: Ubuntu 24.04, uv, Python from `.python-version`, Node 22.12.0 from nodejs.org (SHA-256 checked), gitleaks
(version and SHA-256 as in `validate.yml`), Google Chrome stable, git, build tools and a non-root user. Every pin is in
`dev_tools/devenv/versions.conf` and `tests/test_devenv_1974.py` fails if Node, gitleaks, playwright-core or any workflow
uv version drift from the workflows. The workflows' `setup-uv` has no version input (latest), so the image pins one.

| Command | What it does |
|---|---|
| `build [--no-cache]` | Builds `ca-devenv:<content-hash>` (and `latest`). `run` and `shell` build it when it is missing. |
| `run [--bind] [--memory 4g] -- <cmd...>` | Throwaway container (`--rm`) on a fresh copy of the checkout at `/work` (snapshot mode, the default); `--bind` mounts the live checkout instead. `python scripts/test.py unit` and `... ha` work as on CI. |
| `shell [--snapshot]` | Interactive bash in the same container, on the live checkout by default so edits are kept. |
| `clean [--all] --yes` | Removes only volumes and images labelled `ca.devenv=1` with a `ca-devenv` name: this checkout's venv and snapshot volumes (`--all`: every checkout's, the shared cache and the images). Without `--yes` it lists. |
| `--repo PATH` | Use another checkout or worktree (the script from one checkout can drive another). |

How it works:

- **Git in a worktree.** A worktree's `.git` file holds a host path (`gitdir: C:/.../.git/worktrees/<name>`). The launcher
  mounts the common git directory read-only at `/ca-git-common` and mounts a generated `.git` file (`gitdir: /ca-git-common/worktrees/<name>`)
  over `/work/.git` (a main checkout's `.git` directory is mounted read-only at `/work/.git`; with `--snapshot` also at `/src/.git`).
  So `/work` is an ordinary checkout in every mode and tools find the repository and its `.gitignore` by walking up (ruff, for
  one, otherwise walks the venv volumes). No `GIT_DIR`, `GIT_WORK_TREE` or `GIT_CONFIG_*` variable is set: a git that a test starts
  in its own temporary repository must not be pointed at the real, read-only one. `safe.directory`, `core.filemode=false` and the
  host's `core.autocrlf` come from a generated, mounted `~/.gitconfig`. No host file is edited.
- **Snapshot mode (the `run` default) is a fresh copy every run** (like a CI checkout: stale ignored files such as `.pytest_cache` or `reports/` do not
  carry over), and strips CR from the copied `*.sh` files, so a Windows working copy that is not yet renormalized still runs them.
  The bind mount (`run --bind`, `shell`) cannot do that; there, renormalize (`git add --renormalize .`) or those scripts fail with `$'\r': command not found`.
- **Venvs and caches.** `scripts/test.py` puts its venvs at `<repo>/.venv-test` and `<repo>/.venv-test-ha`; a named volume is
  mounted over each, per checkout (`ca-devenv-<id>-venv-test[-ha]`). The uv, npm, pytest, ruff and mypy caches and Python's
  `__pycache__` share one volume (`ca-devenv-cache`).
- **Environment.** Only `CA_*` (except host-path knobs such as `CA_COMPONENT_ROOT`), `TZ`, `CI`, `PYTHONHASHSEED`,
  `COVERAGE_FILE`, `NO_COLOR` and `FORCE_COLOR` are forwarded, by name. `CA_HA_WORKERS` and `CA_UNIT_WORKERS` default to 2.
- **Secrets.** `.deploy.env`, `.env` and `tools/.env` are masked with an empty file wherever the checkout is mounted (`/work`,
  or `/src` with `--snapshot`); `--snapshot` copies only tracked and untracked-not-ignored files.
- **Memory.** Each container has `--memory` (default 4g, `CA_DEVENV_MEMORY`) with swap off. Run one suite at a time.
- **Browser and Node checks, secret scan** (exactly as `validate.yml`): `run -- bash -c 'for t in i18n_runtime i18n_conformance i18n_dashboard learning_display_1775 emitter_display_1775 engine_views_1775 engine_name_f6 rooms_panel_1353 scorecard_without_v3_1904 analysis_redesign warn_icon_1928 rooms_card_1930 rooms_view_1930; do node tests/$t.mjs; done'`,
  `run -- ca-browser-checks` and `run -- gitleaks dir . --config .gitleaks.toml --redact --no-banner --exit-code 1`.
- **Mutation testing** (#1972): mutmut needs Linux `fork`, so `run -- uvx mutmut ...` is the way to run it locally on Windows (it installs and imports in the image; it needs the `[mutmut]` configuration of #1972 before any command works).
- **Secret scan:** run it before the tests. The real-HA tier writes JSON fixtures to `.pytest_cache/realha/` (gitignored) that the scan flags as a generic key; CI scans a fresh checkout, so remove that folder if you scan afterwards.
- **Timing probes need snapshot mode.** `tests_ha/test_loop_responsiveness_1728.py` measures event-loop lag; on the live bind mount (slow file system calls) it failed 4 of 8, in snapshot mode all 8 passed. Do not use `--bind` for it.
- **Measured (Docker Desktop, 22 CPUs, 2 workers, 4 GB cap):** unit slice `CA_UNIT_SHARD=1/10` (2512 tests) 319 s on the bind mount, 263 s in snapshot mode (copy included); the copy itself is about 23 s per run (a do-nothing command: 4 s with `--bind`, 27 s in snapshot mode); peak container memory 1.7 GB (unit) and 1.4 GB (real-HA).

## Running Tests

```bash
python scripts/test.py                     # both tiers (default "all")
python scripts/test.py unit                # tests/ against stubbed HA
python scripts/test.py ha                  # tests_ha/ against real HA (via WSL on Windows)
python scripts/test.py unit tests/test_classifier.py -k hot   # extra args go to pytest
python scripts/test.py unit --cov=custom_components/climate_advisor --cov-report=html   # report in htmlcov/
```

- The unit tier always runs with `-W error::pytest.PytestUnraisableExceptionWarning -W error::RuntimeWarning`.
- A skip caused by a missing or stubbed package is turned into a failure (`tests/conftest.py`).
- **Parallel runs:** `CA_UNIT_WORKERS` and `CA_HA_WORKERS` set the pytest-xdist worker count, as a number or `auto`.
  Unset or `0` runs serially. CI uses `4` for both.
- **Fastest local unit run:** `CA_UNIT_SHARDS=4 CA_UNIT_WORKERS=2 python scripts/test.py unit`. It runs four
  duration-balanced slices of the unit tier at once, each a pytest process with 2 workers, prefixes each slice's output with
  `[K/4]` and ends with each slice's time. That is 8 processes, the same memory as `CA_UNIT_WORKERS=8`, but faster:
  4 min 26 s against 7 min 50 s on a 24-core dev container (measured back to back, 2026-11-07), probably because
  one process ends on a long tail of slow `test_sim_generator` tests that four slices share out. Keep slices x workers
  near 8 on a RAM-limited machine (each worker holds about 1.8 GB); `auto` workers can run out of RAM.
- **Recommended local real-HA run:** `CA_HA_SHARDS=4 CA_HA_WORKERS=2 python scripts/test.py ha` (owner decision,
  2026-11-08, #1480). It runs CI's four slices at once, each a pytest process with 2 workers, prefixes each
  slice's output with `[K/4]`, ends with each slice's time, and fails if any slice fails, so a failing slice is the same
  as the failing `ha-real (K/4)` job. On a 24-core / 31 GB dev container it took 91 s, against 103-155 s for one
  `CA_HA_WORKERS=auto` process (12 workers there) and 88-89 s for one `CA_HA_WORKERS=8` process. About 8 processes in
  total is the sweet spot: more is slower, not faster (4x4: 123-130 s, 4x6: 160 s, 3x8: 155 s, 6x4: 162 s). Measured
  back to back on 2026-11-08 with identical pass counts (610 passed, 1 skipped). The box was shared with other
  sessions' test runs, so run-to-run noise is large (the same `auto` run took 103-155 s, and 232 s under contention).
  RAM is not the limit (at least 19 GB stayed free). Not supported on Windows (WSL): use `CA_HA_WORKERS` or
  `CA_HA_SHARD` there.
- **One CI slice:** `CA_UNIT_SHARD=K/10` runs only the Kth of the ten slices, exactly as CI's `unit (K/10)` job does,
  to reproduce a failure in that job. `CA_HA_SHARD=K/4` does the same for an `ha-real (K/4)` job.
- **How the slices are dealt:** `tools/pytest_shard.py` spreads the tests listed in `tools/test_durations.json`
  (measured CI times of the tests that take 2 s or more) longest-first over the slices, then deals the rest to the
  least-loaded slice, and runs each slice's slow tests first. Tests the file does not list (all of `tests_ha/` today)
  weigh the same, so with nothing listed the split is plain round-robin. Refresh the file when the slow tests change:
  `python tools/test_durations.py --from-ci 3` (needs `gh`) or `python tools/test_durations.py <job logs>`. A stale
  file still runs every test exactly once; it only balances the slices less well.
- **Order-dependence guard (#1186):** `python scripts/test_changed_isolated.py [--base origin/main] [--all]` runs each
  changed `tests/test_*.py` in its own pytest process. CI runs it with `--strict`.

### Real-HA tier: the house, markers, revert-proof, snapshots (Step 2, Issue #1127)

`tests_ha/` runs Climate Advisor inside a real Home Assistant core, under HA's own leak checker (#1102). It is Tier B
of the [Sim Harness](sim-harness-brief.md#tier-a-and-tier-b). `tests_ha/house/` builds one small real home:

- the simulated thermostat (`ca_dev_thermostat_sim`, which runs Climate Advisor's heat-flow math);
- a real `WeatherEntity` with a forecast service;
- contact sensors, an optional fan and a notify service;
- the unit system and a frozen clock.

Use the `make_house` fixture. Do not hand-build a coordinator to test lifecycle, listener, timer, persistence or
unit-handling behavior.

```python
house = await make_house(units="us", profile="scripted", fan="whf", contacts=["window"], startup="cold")
await house.open("window"); await house.advance(minutes=30)   # 30 s slices, timers fire on time
house.thermostat.mode / .setpoint_f / .indoor_f / .action / .fan_mode
house.calls          # every service call with origin "occupant" | "ca:<n>" (n-th instance) | "other"
await house.occupant_presses_fan(True); await house.occupant_sets_thermostat(mode="heat", setpoint_f=70)
await house.reload_zone(); await house.restart(down_for_seconds=0); await house.close()
```

* `profile`: `closed_loop` (the default; physics runs) or `scripted` (all k values are zero, and the test sets indoor
  with `set_indoor`).
* `units`: `us` or `metric`. It sets HA's unit system and Climate Advisor's `temp_unit` together, because a mismatch
  makes HA reject every setpoint.
* `fan`: `None`, `whf`, `whf_dual`, `whf_command_only` or `hvac_fan`. The `make_house` docstring in
  `tests_ha/house/builder.py` describes these and the other keyword arguments.
* `startup`: `cold` leaves the 300 s override-suppression window open. `settled` (the default) advances past it.
* Lifecycle: `close()` unloads Climate Advisor, then the sim, and HA's autouse `verify_cleanup` is the safety net.
  `restart()` unloads and sets up again on the same `hass` and config dir, so it exercises persistence but not HA boot
  ordering. `restart(while_down=fn)` runs `async def fn(house)` while Climate Advisor is unloaded (an occupant press
  while HA is down).
* **The 30 s slices pitfall:** `advance()` fires timers only at the end of each slice (`tests_ha.house.builder.SIM_STEP`).
  A timer due mid-slice runs at the slice's end, at the same virtual instant as the next `occupant_*` call. The
  occupant's change then lands inside CA's echo guard (3 s for mode, 30 s for setpoint) and goes undetected, which a
  real household would not see (#1235 observation A). To test occupant timing near a CA write, monkeypatch `SIM_STEP`
  to 1 s, or place the change at least 3 s (mode) or 30 s (setpoint) after the write.
* Markers: `house`, `goldens`, `snapshot` and `slow`. `tests_ha/pytest.ini` sets `--strict-markers` and `timeout = 60`.

**Revert proof.** A real-HA test for an escaped bug is worth having only if it fails on the code from before the fix:

```bash
python scripts/revert_proof.py 'b686a05^' tests_ha/test_escaped_bugs.py::test_observe_only_does_not_release_blower
python scripts/revert_proof.py '2507a19^' tests_ha/test_escaped_bugs.py::test_manual_fan_survives_restart
python scripts/revert_proof.py 1df0246   tests_ha/test_escaped_bugs.py::test_reloaded_zone_leaves_no_ghost
```

The script extracts `custom_components/` at the commit with `git archive` into a scratch directory
(`CA_COMPONENT_ROOT`). It requires the tests to fail there and to pass on the working tree, and it never checks out,
resets or stashes anything. Exit codes:

- `1`: the tests did not fail pre-fix.
- `2`: the tests failed on the working tree.
- `3`: the old tree would not import. Use `--reverse-patch <fix-commit>` instead.

| Bug | Test | Pre-fix commit |
|---|---|---|
| #1108 observe-only releases the person's fan | `test_observe_only_does_not_release_blower` | `b686a05^` |
| #1045 manual fan switched off after restart | `test_manual_fan_survives_restart` | `2507a19^` |
| #1102/#1117 ghost copy after a settings save | `test_reloaded_zone_leaves_no_ghost` | `1df0246` |

**Snapshots (#945).** `tests_ha/test_snapshots.py` compares the real briefing, notifications, Status, Next User
Action, Next Automation and fan cards with `tests_ha/snapshots/test_snapshots.ambr`, across a set of reference days.
CI never passes `--snapshot-update`. To update the snapshots on purpose, run
`python scripts/test.py ha --snapshot-update tests_ha/test_snapshots.py`. Then paste the before and after text in the
PR and say why the occupant is better off.

### Freeze guards (Issue #1728)

Three checks stop background work from freezing Home Assistant (the #1722 problem). They test and report only. Production does not change.

**Classify a new executor job.** `tests/test_executor_job_registry_1728.py` fails the unit tier when a callable handed to `_executor_job`, `async_add_executor_job` or `_process_job` has no entry in its `REGISTRY`, or when an entry is stale. The failure message names the missing id. Add an entry keyed `"<file>:<callable>"` (for example `"coordinator.py:self._chart_log.save"`), built with one of the helpers `io(...)`, `short_cpu(...)`, `worker(...)`, `forwarder(...)`, `over_budget(...)` or `worker_fallback(...)`:

- `io`: file, network or client work. Say why in `reason`.
- `short_cpu`: pure Python CPU. Give `ms`, the measured worst case on x86 (thread CPU, GC off), and `at`, the input size you measured on. It must be under 0.5 s. If it can run longer, make it a worker job instead: see [process-offload-brief.md](process-offload-brief.md#adding-a-job).
- `worker`: a `process_offload.JOBS` name run through `_process_job`.
- `forwarder`: a wrapper that only passes its parameter on. Nothing to cost.
- `over_budget`: known debt. The pinned set is empty (`V4Archive.load` was reclassified in Issue #1730). Do not add to it: a new heavy job becomes a worker job.
- `worker_fallback`: the thread fallback that runs a whole worker job when a worker process cannot start. Only `process_offload._thread_run` is pinned here.

An `io` entry with `cpu_ms`, or a `short_cpu` entry, above 60% of the budget must carry `near_budget=True` and say it is tracked for moving to a worker. Costs are measured with GC off; GC is a process-wide cost, reported by the perf probe.

A local `def` or `lambda` entry also lists `calls`. If the job starts calling something heavier, the entry goes stale and you must re-read and re-measure.

**Run the loop-responsiveness test** (real Home Assistant, needs WSL on Windows):

```bash
python3 scripts/test.py ha tests_ha/test_loop_responsiveness_1728.py -n 0 -s -o log_level=WARNING
```

`-s` shows the measured lag. Each test prints one line per job: `[loop-lag] <label>: idle[...] busy[...] loss=N% allowed_p99=N ms`. `idle` is the baseline measured in the same test, `busy` is the loop while the job runs. A worker test passes when busy p99 lag is at most max(15 ms, 4 x idle p99) (25 ms on a one-core runner) and at most 15% of ticks are lost. Each job also has a thread-mode control. It runs the same job in a real executor thread and must fail the same limits. That proves the probe would have caught #1722. If a control passes, the test history is too small or the probe is broken. Do not loosen the thresholds to make a worker test pass: a worker test that fails means real loop starvation.

**Run the CPU report** (report only, never fails):

```bash
python tools/simulate.py --generate 5 --seeds 1 --perf-report            # writes perf_report.json
python tools/simulate.py --generate 5 --seeds 1 --perf-report out.json --perf-lines
```

It prints a table at the end of the run and writes JSON. The tables are executor jobs (thread CPU, flagged over 500 ms), loop callbacks (flagged over 10 ms, highlighted over 20 ms), scheduler tasks and worker jobs. GC pauses are excluded. `--perf-lines` also counts lines run in a few hot functions (slower). The probe defers GC, so with `--perf-report` the run's `peak_rss` reads about 300 MB high: read memory from a run without it. The nightly `generated-days` shards each upload their file as the `perf-report-<shard>` artifact. See the [Sim Harness Brief](sim-harness-brief.md#perf-probe-report-only-issue-1728).


## Running everything CI runs

Issue #1971. `python scripts/test.py check` (`scripts/ci_check.py`) runs the CI pull-request gate locally, in CI's order:
`validate`, `ruff-check`, `ruff-format`, `gitleaks`, `i18n-node`, `browser-node` (the `lint` job), then `simulate-integrity`
(the pre-commit hook; no CI twin), `unit`, `isolated`, `ha`, `coverage` (combines the unit and ha data like the `coverage`
job, then `tools/coverage_ratchet.py check`) and `typing`.

- **One source of truth:** `scripts/ci_checks.toml` lists each step (argv lists, the CI job it mirrors, the tools it
  needs, the pinned tool versions). `tests/test_ci_checks_manifest_1971.py` parses `.github/workflows/validate.yml` and
  fails when a PR-gate job has a check the manifest lacks (or the reverse), when the `node tests/...` lists differ, or
  when the gitleaks, Node or playwright-core pins differ. CI-only plumbing (checkout, setup-uv, setup-node, artifact
  upload/download, the dependency-sync steps) is allowlisted in that test, each with its reason. Adding a CI check means
  adding it to the manifest in the same PR.
- **Pre-push** runs the whole `check` (hook id `ci-check`); commits keep the quick hooks. CI always runs everything.
- **Missing tools fail** the step with an install hint; Node and gitleaks versions that differ from CI's only warn.
- **gitleaks** scans a copy of the files git would commit (tracked plus untracked, not ignored; `scripts/ci_gitleaks.py`), the files CI's fresh checkout holds, not git-ignored ones such as `.deploy.env` or `reports/`.
- **Subsets** (`--only`, `--skip`, `--changed`, `--tier`, pytest args after `--`) print `SUBSET RUN — not equivalent to
  CI`. A run of part of the suite leaves out the coverage step and the coverage flags, and says so.
- No shell is used: every step is an argv list. Windows and Linux are both supported; on Windows the real-HA tier uses
  WSL (or run the whole check in the dev container: `py -3 scripts/devenv.py run -- python scripts/test.py check`).
## Time zones and units (Issue #1970)

Most tests run with Home Assistant in UTC and Fahrenheit, which hides bugs that only a household elsewhere sees. Three
settings change that; unset, every run is exactly as before. The single list of combinations is `tools/tz_unit_matrix.py`
(each row says why it is there); `tests/test_tz_unit_matrix_1970.py` fails when it and the workflows disagree.

| Setting | Effect |
|---|---|
| `TZ` | The host (libc) clock zone. Windows cannot change it; use the dev container. |
| `CA_TEST_HA_TZ` | Home Assistant's configured zone: the stub `dt_util` in the unit tier (`tools/sim_harness/ha_stubs.py`) and `make_house` in `tests_ha`. |
| `CA_TEST_TEMP_UNIT` (`F` or `C`) | The default `temp_unit` and unit system of the unit-tier fixtures (`ca_temp_unit`, `ca_ha_unit_system`) and of `make_house`. A test that pins a unit or zone keeps its pin. |

`python scripts/test.py unit -m tz_sensitive` runs the marked subset; each run prints its combination in the header.

- **PR (`validate.yml`, job `tz-matrix`)**: the marked tests of both tiers in 7 combinations: Home Assistant in Chicago
  (northern clock change) and in Auckland (southern, opposite dates) on a UTC host, Chicago on both clocks, Kolkata
  (+5:30, no clock change) on both, Lord Howe (30-minute clock change) under a Chicago host, Kiritimati (+14, date line)
  on both, and one Celsius run.
- **Nightly (`nightly-tz-unit.yml`)**: the full unit tier in 3 combinations (one Celsius), plus every golden scenario on a
  Celsius install (`python tools/simulate.py --unit celsius`; the harness converts at the thermostat boundary and no golden
  file changes; text, temperatures and setpoints are judged by meaning in the install's unit, `tools/sim_harness/celsius_judging.py`). Scenarios whose assertions cannot be judged in Celsius are listed in
  `tools/sim_harness/celsius_replay.py::NOT_COMPARABLE_IN_CELSIUS` (empty since #1976), printed as not comparable and never counted as passes;
the list only falls. A scenario whose own `temp_unit` is already Celsius (every generated household) states its numbers in
  thermostat units and is never converted again. The run is skipped, successfully, when `main` has not moved since the last successful run
  (`tools/nightly_skip_check.py`); a manual run always runs. A failure files a `nightly-failure` issue naming the
  combination and `nightly-autofix.yml` diagnoses it.
- **Self-improving**: a fix for a time-zone or unit problem is recorded with `python tools/add_fix_entry.py ... --tag timezone`
  (or `--tag unit-system`); `tools/check_fix_markers.py` (lint job) fails when a tagged fix has no test that names its issue
  and carries `tz_sensitive` / `unit_sensitive`. When the nightly finds a failure that exists only in some combination:
  fix it, mark the test, and add the combination to the PR matrix (`PR_MATRIX` and the `tz-matrix` job).

## Simulator

`tools/simulate.py` is a report and CLI shell over `tools/sim_harness/`, which drives the **real** production
`AutomationEngine` headless, with FakeHass and a virtual clock. There is no second simulator to keep in sync (#236).
See the [Sim Harness Brief](sim-harness-brief.md).

```bash
python tools/simulate.py                  # all golden scenarios (tests/test_production_harness.py runs them too)
python tools/simulate.py -s NAME -v       # one scenario, with its decision timeline
python tools/simulate.py --check-integrity
python tools/simulate.py --generate 20 --seeds 1 2 --waiver-ledger tools/sim_harness/nightly_waivers.json --issue-state offline
python tools/simulate.py --generate-day <day_seed>   # replay one generated day from a failing run's log
# one nightly shard's share, then the whole run's ledger verdict (Issue #1740):
python tools/simulate.py --generate 20 --seeds 1 3 --waiver-ledger tools/sim_harness/nightly_waivers.json --ledger-defer-stale --hits-out shard_hits.json
python tools/simulate.py --judge-hits shard_hits.json other_shard_hits.json --waiver-ledger tools/sim_harness/nightly_waivers.json
```

Goldens in `tools/simulations/golden/` are locked. Each file's hash is signed into `MANIFEST.json`, and the pre-commit
hook runs `--check-integrity` on any golden change. Only `python tools/simulate.py --sign NAME` updates the manifest,
after a human has reviewed the scenario card. The full policy is in
[claude.md, Golden Simulation Test Policy](../claude.md#golden-simulation-test-policy). On Windows, run `--fix-crlf`
before `--sign`.

## Linting

[Ruff](https://docs.astral.sh/ruff/) settings are in `pyproject.toml` (line length 120). CI runs exactly these
commands:

```bash
uv run --locked --only-group test python tools/validate.py
uv run --locked --only-group test ruff check .            # add --fix to auto-fix
uv run --locked --only-group test ruff format --check .   # drop --check to format
```

The pre-commit hooks (ruff `--fix`, ruff-format, gitleaks on staged changes, validate and the golden integrity check) and the rule about
re-staging files are in [claude.md, Pre-commit Hooks](../claude.md#pre-commit-hooks).

## CI

| Workflow | Job | What it runs | Required on `main` |
|---|---|---|---|
| `validate.yml` | `validate-and-test` | The gate: passes only when `lint`, all ten `unit` slices, `isolated`, `coverage` and `typing` pass | yes |
| `validate.yml` | `lint` | `tools/validate.py`, `ruff check .`, `ruff format --check .` | via the gate |
| `validate.yml` | `unit (K/10)` | One tenth of the unit tier each, balanced by measured test times (`CA_UNIT_SHARD=K/10`, `CA_UNIT_WORKERS=4`), in parallel, with coverage | via the gate |
| `validate.yml` | `coverage` | Combines every unit and real-HA slice's coverage and runs the per-module ratchet (`tools/coverage_ratchet.py check`); table in the job summary | via the gate |
| `validate.yml` | `typing` | Strict mypy ratchet (`tools/typing_ratchet.py --base <base branch>`) in the real-HA environment; table in the job summary | via the gate |
| `validate.yml` | `isolated` | Changed unit test files, each alone (`CA_UNIT_WORKERS=4`); on a pull request also `tools/check_commit_identity.py`, which fails a commit in the PR authored, committed or co-authored by an AI identity (claude.md, "No AI as a contributor") | via the gate |
| `validate.yml` | `ha-real` | The gate: passes only when all four `ha-real (K/4)` slices pass | yes |
| `validate.yml` | `ha-real (K/4)` | One quarter of the real-HA tier each (`CA_HA_SHARD=K/4`, `CA_HA_WORKERS=4`, `--durations=15`, 8-minute cap), in parallel, with coverage | via the gate |
| `validate.yml` | `ci-timing` | Warning only (Issue #1745): after every job, `scripts/ci_job_times.sh warn` emits a `::warning::` annotation for any job in the run that finished having used more than 75% of its `timeout-minutes`. Never fails; not required | no |
| `hassfest.yml` | `validate` | Home Assistant's Hassfest | yes |
| `hacs.yml` | `hacs` | HACS validation | no |
| `codeql.yml` | `Analyze (python / javascript-typescript / actions)` | CodeQL code scanning on pushes to `main`, every pull request to `main` (forks included) and weekly. Replaces GitHub's default setup, which did not analyse fork pull requests, so the "protect main" ruleset's code-scanning and code-quality rules could never clear on an outside contribution (#1753). Default setup must stay off (Settings → Code security → CodeQL analysis → Switch to advanced) or GitHub rejects these results | via the ruleset |
| `nightly.yml` | see [§Nightly](DEVELOPMENT.md#nightly) | Scheduled runs | no |
| `nightly-startup-check.yml` | `check` | Every 6 hours: files a `nightly-failure` issue for a scheduled nightly that never started (see [§Nightly](DEVELOPMENT.md#nightly), #1848) | no |
| `ha-compare-weekly.yml` | `compare` | Every golden on FakeHass and on real HA, with a diff report | no |
| `badges.yml` | `unit (K/10)`, `ha`, `publish` | Both tiers with coverage, then the README badges (see [§Test badges](DEVELOPMENT.md#test-badges)) | no |

If tests pass locally but fail in CI, check that any new test dependency is in the `test` group and that `uv.lock` was
regenerated, because CI uses `--locked`.

**Timeout guards (Issue #1745).** A job that hits its `timeout-minutes` is reported as "cancelled", and in Issue #1743 that, plus a slow real-HA driver, went unnoticed for three merges (`ha-real` slices grew from about 2 minutes to the 8-minute cap and the gate showed only `ha-slice=cancelled`). Three guards:

* The gates `validate-and-test` and `ha-real` run `scripts/ci_job_times.sh timeouts` before their verdict step. A cancelled job gets an `::error::` annotation, "`ha-real (2/4)` timed out or was cancelled after 8 min (limit 8 min)", read from the run's jobs API (`actions: read`, plus `contents: read` to check out the script). The pass/fail verdict is unchanged: the report step never decides it, and the checkout and the report step are `continue-on-error`, so neither can keep the verdict step from running.
* `ci-timing` (here and in `nightly.yml`) runs `scripts/ci_job_times.sh warn`: a `::warning::` for any job past 75% of its limit; the job is `continue-on-error` and nothing `needs` it, so it can never fail a run or change a gate. The limits each workflow step passes (`LIMITS`) are the jobs' `timeout-minutes`; `tests/test_ci_job_times_1745.py` fails when they drift apart, so changing a job's cap means changing the step's `LIMITS` too.
* The real-HA driver counts its own clock steps and fails a scenario that takes far more steps than its simulated time warrants; see `tests_ha/realha_session.py` and [sim-harness-spec](sim-harness-spec.md). If a real-HA test fails with "clock-step budget exceeded", the message names the timer callbacks the driver stopped at most often: a timer that is not a decision (a measurement, a heartbeat) must be skipped in `RealHASession._next_due_handle`, as the loop-lag probe is.

## Nightly

`nightly.yml` runs every day at 06:17 UTC. You can also start it by hand (`workflow_dispatch`, with `seeds`, default
12, and `days`, default 250).

| Job | What it does |
|---|---|
| `seeds` | Picks fresh master seeds once and prints them, so every job judges the same seeds and a failure can be replayed. |
| `generated-days (shard N/4)` | Four parallel jobs (Issue #1740; the single job reached its 120-minute cap on 2026-11-26). The `seeds` job deals the master seeds round-robin into four lists (shard k takes seeds k, k+4, k+8, ... of the list; with the default 12 seeds that is 3 each, and a shard with no seed runs nothing and passes), so the four shards run exactly the seeds x days of one unsharded run and every seed runs whole. Each shard runs `simulate.py --generate <days> --seeds <its seeds>`, judged by the household promises P1-P7 and the waiver ledger (`--issue-state github`), and keeps its own 120-minute cap (about 4x headroom). It prints each seed's timing and `peak_rss`: read these before raising the cap. Failing scenarios are uploaded as `generated-failures-<shard>`; `perf_report.json` as `perf-report-<shard>` (report only, #1728). The probe defers GC, so `peak_rss` reads about 300 MB high; to judge memory, run a seed without `--perf-report`. A shard also saves its hard hits (`--hits-out`, artifact `shard-hits-<shard>`) and defers the ledger's stale-entry verdict (`--ledger-defer-stale`): a shard that did not reach a waiver's hit must not call it stale. |
| `waiver-ledger` | Runs only when every shard passed. Merges the shards' hits (`simulate.py --judge-hits`) and judges the waiver ledger over the whole run, stale entries included. Fails if a shard that had seeds left no hits file. |
| `surfaces` | Runs `simulate.py --surfaces --generate 50` on the same seeds (P8, ratcheted by `tools/simulations/surface_divergences.json`). |
| `ha-lifecycle` | Runs the full real-HA tier. |
| `ci-timing` | Warning only (Issue #1745): a `::warning::` for any job of the run that used more than 75% of its limit (`scripts/ci_job_times.sh warn`). Never fails (`continue-on-error`). Runs after `report-failure`, so it is never one of the failed jobs that job files. |
| `report-failure` | Runs when any job failed or was cancelled. It files one issue per distinct failure: title "Nightly failure <date>: <jobs>", labels `bug`, `nightly-failure`, `severity: medium`, the failing tests (pytest `FAILED`/`ERROR` lines) and broken household promises (`UNWAIVED <promise> day_seed=<n>`). A job that hit its time limit is "cancelled"; the issue says "`<job>` timed out or was cancelled after 2h 0m 3s" (from the run's jobs API) and the title ends "(timed out)". The signature is the failing tests plus the promise NAMES (seeds change every night) plus `timeout:<job>` for each cancelled job with its ` (shard N/4)` suffix removed, so the same failure on a later night, or a timeout of any shard, comments on the open issue instead of filing a new one, and a timeout never shares an issue with a test failure. Hidden markers `nightly-signature` and `nightly-run` tie the issue to the run. A failed or cancelled job whose log or annotations say `The runner has received a shutdown signal` or `lost communication with the server` (#1848) is reported as "stopped because GitHub's test machine shut down or was lost partway through, with no test failing ... re-running the job is the usual fix" (or "after the failing tests listed here"), never as a timeout; the title ends "(test machine shut down)" and the signature gets `shutdown:<job>`, so repeats share one issue. Nothing re-runs it automatically (a re-run could loop). It needs `issues: write`, `actions: read` and `checks: read` (annotations). |
| `close-resolved` | Runs only when all five other jobs succeeded, on the scheduled run (or a manual run of `main` with the default 12 seeds and 250 days). Open issues with the `nightly-failure` label and both hidden markers (so only ones the workflow filed) whose failed jobs (from the issue's "Jobs" line) are all jobs of this run get a comment linking the green run and are closed as completed; each close is logged. An issue `nightly-startup-check.yml` filed for a run that never started (its `nightly-startup-failure` marker) is closed the same way. An issue for a household-promise hit (seed-specific, so a green night with fresh seeds does not show it fixed) or one labelled `needs-human` stays open, as does anything it cannot read or that was not filed by the workflow. It needs only `issues: write`. |

**A scheduled run that never starts** (#1848: run 47900163342 on 2026-12-07 concluded `startup_failure` with no job)
has no `report-failure` job, and GitHub sent no `workflow_run` event for it (every other completed nightly has a
`nightly-autofix.yml` run; that one has none), so nothing was filed. `nightly-startup-check.yml` runs every 6 hours (and
by hand), looks at this repository's scheduled `nightly.yml` runs on the default branch (read from the API: a schedule
event has no repository payload) created in the last 72 hours, and files a `nightly-failure` issue for each that
concluded `startup_failure`, or failed with no job (a cancelled run with no job was cancelled by a person while queued).
It uses the same signature marker (one signature for every startup failure, so a repeat comments on the open issue)
and adds `<!-- nightly-startup-failure: <run id> -->`; a run whose marker is already in an issue (any label) or comment by
`github-actions[bot]` from the last 72 hours is skipped, and a failed read files nothing (the next check retries). The issue has no
`nightly-run` marker, so the auto-diagnosis never picks it: there are no logs to read. `issues: write`, `actions: read`.

To replay a failure, run `python tools/simulate.py --replay-generated <file>` on the downloaded artifact, or
`--generate-day <day_seed> --profile <profile>` with the values from the log.

### Automatic diagnosis (`nightly-autofix.yml`)

When the nightly run finishes with a failure or is cancelled (a job over its time limit cancels the run; Issue #1740), `nightly-autofix.yml` finds that run's `nightly-failure` issue and runs Claude (`anthropics/claude-code-action`,
logged in by workload identity federation, see below) with the project's investigation method: docs first, then the failed logs and a
local reproduction, the root cause with evidence, the regression origin, and the mirror check. Claude posts one
plain-English diagnosis comment on the issue. Only when it can demonstrate a fix (a regression test shown to fail
without it, the version bump, CHANGELOG, fix_history, translations, `tools/validate.py`) does it open a **draft** PR
whose body starts "Fixes #N."; otherwise it labels the issue `needs-human`. It never merges, deploys, pushes to `main`,
edits workflows or goldens, or credits an AI as a commit author or co-author: the owner reviews the draft and decides. Run it by hand for one
issue with **Actions → Nightly failure auto-diagnosis → Run workflow** (the issue number). For a timeout the prompt
tells Claude the diagnosis is about runtime: which job and shard, how long it ran against earlier runs (`gh run list` /
`gh run view --json jobs`), and what grew (per-seed timings, the `perf-report-<shard>` artifact, recent changes). It
cannot edit workflows, so a raised cap or more shards is a proposal in the comment.

**What it trusts (Issue #1760).** The agent holds a write token, and anyone can comment on a public issue, so nothing
a stranger writes may reach it. The only trusted authors are the repository owner and `github-actions[bot]` (what
`report-failure` writes as); collaborators and `claude[bot]` are not trusted for now. They are defined once, in the
`TRUSTED_AUTHORS` variable of the "Find the issue" step, and one jq filter, in `.github/scripts/trusted_snapshot.sh`,
applies it everywhere (the quality-scale report uses the same script).
- **Trigger.** A `workflow_run` starts it only when the run is this repository's own `.github/workflows/nightly.yml`, on the default branch, started by the schedule or a manual dispatch (so a fork's same-named workflow cannot), and failed or was cancelled. The step then checks the chosen run again through the API (path, head repository, default branch, event), in both modes, because a run id is only text: a manual run with a run id that is not such a run fails; an automatic one ends. A manual dispatch needs write access anyway.
- **Which issue.** Only open issues labelled `nightly-failure` that a trusted author opened. After a run, the issue must contain the exact `<!-- nightly-run: <run id> -->` marker in trusted text (its body, or a trusted comment: a repeat failure puts the marker in a `github-actions[bot]` comment; all comment pages are read; a bot comment counts only if it carries a `nightly-run` marker, so the #1625 failure report and other bot text are not read). `autodiag_failure.py` escapes `<` in what it posts, so the agent's own words cannot plant a marker. By hand, the input must be a number, the issue must carry the label and a trusted opener, and the run id is the last marker in trusted text; with none, or with anything else wrong, the run fails with a message and starts no agent. Automatic runs with nothing matching just end.
- **What the agent reads.** Not the issue. The step writes a snapshot of its title, body and trusted comments, copies it into the checkout as `.autofix/issue.md` (inside the workspace, where the agent can read it, after checkout so it is not removed, and in `.git/info/exclude` so it is never committed), and the prompt tells the agent to read that file. This filtered snapshot is the security control.
- **Permissions.** `--permission-mode default` denies whatever is not allowed. `gh` is limited to `gh run view` and `gh run download` of the selected run id (least privilege only: `gh run view <id> --job <job id>` can still show another run's job, but the agent has no way to list other runs or jobs; never `gh run list`: a fork's `pull_request` run of a same-named workflow file would be listed with attacker-chosen names, and a download lands in the workspace), `gh issue comment` and `gh issue edit` for the selected issue number only, and `gh pr create`; there is no `gh api` or `gh pr list`. The earlier-runs timings a timeout diagnosis compares with are computed by the find step from this repository's own schedule/manual nightly runs (last 14 on the default branch, from the API, each run's branch, event, time and conclusion with its jobs; best-effort, a failing call leaves a gap and a warning, never a failed step) and staged as `.autofix/recent_runs.tsv`. This is least privilege, not a boundary: the agent can still run python, uv and git, which can run arbitrary code, so the snapshot, not the allowlist, keeps hostile text away from it. The step scripts take every value from `env`, never from `${{ }}` inside `run:`.
- **Open PRs.** The run skips an issue that an open PR already fixes ("Fixes #N"), but only PRs by a trusted author or `claude[bot]` count, so an outsider's PR cannot switch the diagnosis off. The checkout keeps no credentials (`persist-credentials: false`); the action pushes with its own app token.

**When the diagnosis itself cannot run** (Issue #1625). The action hides Claude's output because the repo is public, so
a failed Claude step used to leave only "is_error:true" in the log. A follow-up step now runs
`.github/scripts/autodiag_failure.py`. It reads only the final error message from the action's `execution_file`
(never the transcript), redacts anything token-like, and names the kind of failure: **authentication** (the federation login was
refused), **out of credit** (the Anthropic organization behind the federation rule needs credit; #1764), **usage limit**, **API unavailable**, **turn limit** or
**unknown**. It writes that to the job summary, comments it on the nightly-failure issue and labels the issue
`needs-human`. `claude.yml` (the `@claude` responder) runs the same script on failure, writing only to its job summary.

**Which tool calls the allow-list refused** (Issue #1764). After every diagnosis, `autodiag_failure.py --denials` lists
the refused tool calls from the execution file's result in the job summary and log: the tool and a short, redacted form
of its input only (never output or the transcript). Use it to tune the allow-list. The prompt asks the agent for one
plain command per Bash call (no `cd`, no `;`, `&&` or `|`, no `>` redirection, no `VAR=value` prefix), to read logs
with `gh run view <id> --log-failed` or `--log --job <job id>` directly and to search with the Grep tool: the four
calls refused in #1848's diagnosis were all refused for their shell form, not for what they did (#1848).

**When the diagnosis ends without a comment** (#1848). Run 48137493788 ended cleanly after 28 turns, posted nothing and
labelled nothing, and the failure report above runs only on `failure()`. The step "Report a diagnosis that finished
without a comment" runs after every diagnosis (`always()`), after the failure report. It is skipped when the failure
report posted (that step's `posted` output is set only when its comment went up), so the two never both post. Otherwise,
if `claude[bot]` has not created or edited a comment on the issue since the find step started (other
`github-actions[bot]` comments, such as a re-run's "same failure again", do not count), it posts
`autodiag_failure.py --no-comment` (the diagnosis finished, was stopped or ended with an error, from the Claude step's
outcome, without one; the refused tool calls as `--denials` lists them, redacted, never the transcript; and the run
link) and labels the issue `needs-human`.

### Submission check (`submission-check.yml`, Issue #1683)

Reads each new issue and pull request and posts one comment: what's missing and how to complete it, or that the submission is complete. It sets `needs-info` / `submission: complete`, and `hypothesis` when the bug form says so. The rules for contributors are in [CONTRIBUTING, The automatic submission check](../CONTRIBUTING.md#the-automatic-submission-check); the logic is `.github/scripts/submission_check.py`, tested by `tests/test_submission_check_1683.py` and `tests/test_submission_check_1700.py` (round 2, with #1560 as the fixture).

| Job | Permissions | Does |
|---|---|---|
| `gate` | contents: read | From the event payload alone: skips the owner, Dependabot, `github-actions[bot]`, the nightly auto-diagnosis's fix PRs (`claude[bot]`, #1746; not even `/recheck` starts it there), `nightly-failure` issues and closed items. Takes the opening, an edit (body or title) or push by the author, a reply by the author, or `/recheck` by the owner. |
| `settle` | none | Waits 5 minutes. Concurrency group per submission with cancel-in-progress, so a newer change restarts the wait. |
| `prepare` | contents, issues, pull-requests: read | Fetches the submission as it is now. Decides the round: two at most, counted from the hidden `<!-- submission-check round=… ai=… kind=… author=… -->` marker in its own comments; `/recheck` adds one. Runs the deterministic checks; from round 2 the author's replies count towards the form's parts, and the "use the form" request is not repeated (#1700). Works out the AI rate limits from the markers of the last 30 days of its comments (`ai=1`): 10 distinct submissions a day overall; per contributor, 3 a day and 30 a month of each kind. A submission counts once. Writes `check.json` and `submission.json`; the latter also carries `round`, `previous_check` (the sections of its last comment, read back) and `attachments` (file names and links from the body and the author's comments). |
| `ai-review` | contents: read, id-token: write | Only when the limits allow. Sonnet through `claude-code-action`, given the job's read-only `GITHUB_TOKEN` and the tools `Read, Glob, Grep, Write`. The submission is only in `submission.json` and is never interpolated into the prompt. Writes `ai_review.json`: `findings`, plus `addressed` (what the update settled), `next_step` and `for_maintainer` (#1700). `continue-on-error`. |
| `post` | issues, pull-requests: write | Runs no AI. Composes the comment, sanitises every AI string (mentions broken, HTML comments and markers stripped, off-repo links removed, 500 characters per item; at most 6 findings, 6 settled points and 3 maintainer items), posts it and sets the labels. From round 2 it opens with "Thanks for the update" and what the update settled, keeps at most 3 AI items under "Still missing", then the next step. AI items about splitting, bug vs feature or scope go under "For the maintainer" and never count as missing; a claimed conflict that doesn't quote two statements is dropped. An older `ai_review.json` without the new fields renders as before. |

No job checks out or runs PR code: `pull_request_target` runs the workflow from `main`.

**How the workflows log in to Claude.** The Claude workflows use Anthropic workload identity federation instead of a
stored token (the submission check's federation use needs this workflow allowed by the rule too). Each job has `id-token: write`; the action requests a GitHub OIDC token and exchanges it for an Anthropic
access token that expires in about 10 minutes. The federation rule, organization, service account and workspace IDs in
the workflow are identifiers, not credentials: what the rule allows (this repository and its workflows) is configured
in the Claude Console. No Claude secret is stored in the repository or its Actions secrets.
(The `anthropic-wif-test.yml` check that exchanged a token on every push was removed; to test the rule, run
**Actions → Nightly failure auto-diagnosis → Run workflow** for a nightly-failure issue.)

**Pinned actions.** Every `uses:` is pinned to a full commit SHA with the version in a comment
(`tests/test_ci_hardening_wiring.py` enforces it); Dependabot's weekly github-actions update moves the tagged ones.
`hacs/action` and `home-assistant/actions/hassfest` publish no release tags, so they are pinned to a branch-head
commit (comment `# main <date>` / `# master <date>`) that Dependabot cannot bump: refresh them by hand now and then with
`git ls-remote https://github.com/hacs/action refs/heads/main` and
`git ls-remote https://github.com/home-assistant/actions refs/heads/master`.

### Quality scale monthly status (`quality-scale-report.yml`)

On the 1st of each month (or by hand: **Actions → Quality scale monthly status → Run workflow**), Claude re-assesses
the integration against Home Assistant's quality scale and posts one status comment on tracking issue #1637:
- counts per tier and the change since last month;
- the rules that moved, with their PRs;
- items that look done but aren't ticked, and any regressions;
- the next suggested items.

It is read-only on the code: it never edits files, the checklist or labels. PRs that complete a rule tick it
themselves (see claude.md, "Home Assistant Quality Scale: direction of travel"). It logs in the same way as the other
Claude workflows. Like the auto-diagnosis, it never reads the public issue itself: a step first writes
`.quality-scale/issue.md` (the owner's and the status bots' text only, via `.github/scripts/trusted_snapshot.sh`) plus
lists of merged PRs (number, merge time, author, title) and `quality-scale` issues (number, state, title), and the agent's only `gh` command is
posting the one comment. On failure, the job summary says why (`autodiag_failure.py`).

## Test badges

The README's second badge row (Issue #1343) shows every test layer, in the same `flat-square` style as the version
badges. `badges.yml` builds them once a day at 07:37 UTC (after the nightly) and by hand, not on every push to `main`: it re-runs both tiers with coverage, and the badges change little between merges. It is
not a required check and never runs on PRs. (The PR jobs collect coverage too since Issue #1644, for the
[coverage ratchet](DEVELOPMENT.md#coverage-and-typing-ratchets).)

| Badge | Source | Example |
|---|---|---|
| coverage | Line and branch coverage of `custom_components/climate_advisor`, both tiers combined (`coverage combine`) | `84%` |
| unit tests | `tests/` JUnit XML and that tier's own coverage | `12,107 passed · 81% cov` |
| real HA tests | `tests_ha/` JUnit XML and that tier's own coverage | `468 passed · 62% cov` |
| goldens | `test_golden_passes_production_engine` cases (Tier A: every golden through the real engine) | `93/93 pass` |
| goldens on real HA | `test_golden_on_real_ha` cases, minus the entries in `tools/sim_harness/realha_ledger.json` | `88 match · 5 triaged` |
| nightly | GitHub's own status of `nightly.yml` on `main` (shields.io `github/actions/workflow/status`) | `passing` |

- **Flow:** the ten `unit (K/10)` jobs (the PR checks' slices) and `ha` run `scripts/test.py` with `--cov=custom_components/climate_advisor
  --cov-branch --junitxml=...` (`COVERAGE_FILE` per tier) and upload `reports/`. `publish` writes a coverage JSON per
  tier and a combined one, runs `python tools/badges.py --out badges` and force-pushes the files as a single commit
  to the `badges` branch. The README reads them through `img.shields.io/endpoint`. The README leaves out
  `strict-typing.json` on purpose: the package is 100% strict and CI job `typing` keeps it so. The file is still
  published, because the READMEs of older releases show it.
- **Honest by design:** a failing test still publishes, and the badge turns red with the failure count. A missing
  report, or one missing unit slice, says `unknown` in grey; it never keeps an old green number.
- **Colours:** coverage ≥90 brightgreen, ≥80 green, ≥70 yellowgreen, ≥60 yellow, ≥50 orange, below that red.
  Tier badges are brightgreen with no failures, otherwise red. The real-HA goldens badge is green while ledgered
  divergences exist.
- **Locally:** `COVERAGE_FILE=reports/coverage.unit python scripts/test.py unit --cov=custom_components/climate_advisor
  --cov-branch --cov-report= --junitxml=reports/unit.xml` (and the same for `ha`), then `coverage json` per data file
  and `python tools/badges.py --out badges`. `reports/` and `badges/` are git-ignored.
- shields.io and `raw.githubusercontent.com` cache for a few minutes, so a new run shows up shortly after it finishes.

## Coverage and typing ratchets

Two Home Assistant quality-scale rules are enforced as ratchets: each module may get better, never worse, and the
recorded state is raised as modules improve. Both run on every PR and push (`validate.yml`) and are part of the
`validate-and-test` gate.

**Coverage (Silver `test-coverage`, Issue #1644).** Every `unit (K/10)` and `ha-real (K/4)` slice runs with
`--cov=custom_components/climate_advisor --cov-branch` and uploads its data file. Job `coverage` combines them (line
and branch coverage, both tiers, the same measure as the README badge), writes `reports/coverage.json` and runs
`python tools/coverage_ratchet.py check reports/coverage.json`:

- a module below its floor in `tools/coverage_floors.json` (less its `tolerance`) fails: cover the new code;
- a new module without a floor below the 95 % target fails: test it, or record its floor deliberately with `update`;
- a floor for a module that no longer exists fails: `update` drops it;
- a module well above its floor is a note: `python tools/coverage_ratchet.py update reports/coverage.json` raises
  the floors (it never lowers one; lowering a floor is a hand edit a reviewer sees).

The per-module table (modules under 95 % first, largest gap first) is in the `coverage` job summary and in each
`badges.yml` run's summary (`report`). To reproduce locally, run both tiers with coverage and combine:

```bash
COVERAGE_FILE=reports/coverage.unit CA_UNIT_SHARDS=4 CA_UNIT_WORKERS=2 python scripts/test.py unit --cov=custom_components/climate_advisor --cov-branch --cov-report=
COVERAGE_FILE=reports/coverage.ha CA_HA_SHARDS=4 CA_HA_WORKERS=2 python scripts/test.py ha --cov=custom_components/climate_advisor --cov-branch --cov-report=
uv run --locked --only-group test coverage combine --data-file=reports/coverage.all reports/coverage.unit reports/coverage.ha
uv run --locked --only-group test coverage json --data-file=reports/coverage.all -o reports/coverage.json
python tools/coverage_ratchet.py check reports/coverage.json
```

With `CA_UNIT_SHARDS` / `CA_HA_SHARDS`, `scripts/test.py` gives each slice its own `$COVERAGE_FILE.K` and combines
them into `$COVERAGE_FILE` at the end. Simpler: download the `coverage-*` artifacts of the PR's CI run.

**Strict typing (Platinum `strict-typing`, Issue #1645).** `[tool.mypy]` in `pyproject.toml` holds Home Assistant
core's general mypy settings plus the strict set it applies to the modules in its own `.strict-typing`; the package
ships `py.typed`. Our `.strict-typing` (repo root) lists every module of the package, and there is no incremental
escape: the whole package is strict, new modules and existing ones alike. Job `typing` (a required part of
`validate-and-test`) runs
`uv run --locked --only-group test-ha python tools/typing_ratchet.py --require-all --base origin/<base branch>`, in
the real-HA environment because mypy has to see the real Home Assistant (in `test` it is a stub). It fails when:

- any module of the package has a mypy error (listed or not), or mypy reports an error outside the package;
- a module is not listed (add it; `--update` adds the clean ones);
- a listed module no longer exists (`--update` drops it);
- a module listed on the base branch was taken off the list.

`tests/test_typing_ratchet_1645.py` also checks, in the normal unit job and without mypy, that every `.py` file of
the package is listed in `.strict-typing` and that the list names nothing that does not exist, so a new module that is
not added fails the unit tests at once. Write new code fully annotated (no bare `Any` returns, no untyped defs) and run
the ratchet locally before pushing.

## Mutation testing

Issue #1972. Line and branch coverage show that the tests *ran* the code, not that they would *fail* if it were wrong
(the point of the "never mirror the logic under test" rule, Issue #434). Mutation testing measures that for the two
modules that make the decisions, `classifier.py` and `automation.py`: [mutmut](https://github.com/boxed/mutmut) 3 changes
one operator, constant or call in a function (a *mutant*) and re-runs the unit tests that cover that function. A test
failure means the mutant is *caught*; a pass means it *survived*: a wrong decision the tests would let through.

**What runs, weekly** (`.github/workflows/mutation.yml`, Sunday 02:11 UTC, or by hand: Actions -> Weekly mutation
testing -> Run workflow). The choice is `tools/mutation_plan.py`, a pure function of the date and the git history (no
stored state):

| Job | Functions | When |
|---|---|---|
| `classifier` | all of `classifier.py` (about 320 mutants) | every week |
| `automation-sNN` | `automation.py` is cut into 74 fixed slices: a function's slice is `sha256(name) mod 74`, so it never moves when other code changes. Week `w` (whole weeks since 2026-01-05) runs the 8 slices starting at `8w` (mod 74), as a matrix of 8 jobs | eight slices a week: **every function is mutated within 10 weeks**; 58-974 source lines per slice, average 330 (`python tools/mutation_plan.py rotation`) |
| `automation-changed` | the functions whose code (compared as syntax trees) differs from the last commit at least 7 days old, plus new ones; up to 1,000 source lines, smallest first (the rest wait for the rotation) | every week there is a change; they are the first thing checked |

Each job is its own runner (limit 300 minutes of the hosted 360). Sizing: about 11 s per mutant with one child process and about 1.3 mutants per source line, so a job capped at 1,000 source lines needs about 238 minutes with one child and about 80 with the three the workflow uses. A weekly run is at most 10 jobs (8 slices, the changed functions, `classifier`). It runs only the unit-test files that import its
module (`tools/mutation_tests.py` computes them, so a new test that imports `classifier` joins by itself), minus the
files in `tools/mutation_tests.json` that cannot run against a mutated tree, each with its reason: tests that read the
production source as text, and the golden/pending scenario runners. A guard test fails if an excluded file is still
selected or an exclusion no longer matches anything. mutmut first runs those files once to record which tests cover
which function, then runs per mutant only the tests that cover that function; the real-HA tier is not part of it.
mutmut makes every mutant of a file before it runs any, which does not fit in memory for the whole of `automation.py`, so
`tools/mutation_plan.py prepare` switches off (`# pragma: no mutate block`) every function the job does not own, in the
job's throwaway checkout; `mutation_run.py` puts the file back afterwards. A mutant that hangs is stopped after
(seconds its covering tests took + 5) x 1 x 2 CPU seconds (`timeout_multiplier`/`timeout_constant` in `setup.cfg`).
`slice=all` on a manual run plans all 74 slices at once, the quickest way to a baseline.

**Report first, then ratchet.** Each run writes the step summary and the `mutation-report` artifact: catch rate per unit
(`classifier.py`, `automation.py#NN`, `automation.py` for the changed job), and the surviving mutants grouped by
function. The catch rate is caught / (caught + survived + no tests + suspicious), less waived mutants. Until
`tools/mutation_floors.json` says `"enforce": true` the run only reports. To switch on the ratchet:

1. Run one full rotation: dispatch the workflow with `slice=all` (or collect ten weekly `mutation-result-*` artifacts).
2. `python tools/mutation_ratchet.py update mutation-result-*.json` records a floor for each unit (it only raises floors).
3. `python tools/mutation_ratchet.py status` lists units without a floor; `python tools/mutation_ratchet.py enable`
   turns enforcement on once every unit has one. Later, `update` raises floors the same way.

From then on a unit more than `tolerance` (1.0) points below its floor fails the run, as does a job that does not
finish (timeout; while enforcement is off a timeout or cancellation goes to the step summary and files no issue), a stale waiver, and a changed `ROTATION_SLICES`. `"enforce_changed": true` additionally fails an
unwaived surviving mutant in a changed function. A failure files a `nightly-failure` issue with `MUTATION-FAIL` lines
(see below) which `nightly-autofix.yml` diagnoses like a nightly failure: each survivor becomes a missing-assertion
test or a waiver.

**Waivers** (`tools/mutation_waivers.json`) are for *equivalent* mutants only: the changed code behaves the same, so no
test could tell. Each entry has the mutant's name, the hash of its function's syntax tree when it was judged, and a
reason. A waiver whose mutant is now caught, no longer exists or whose function changed, or whose function was
deleted, fails the run ("stale"), like the nightly and real-HA ledgers. Add one with
`python tools/mutation_ratchet.py waive <mutation-result-*.json> <mutant name> --reason "..."`. Never waive a mutant
a test could catch; write the assertion (in the occupant's terms, never a copy of the code under test).

**Locally.** mutmut needs `os.fork`: Linux only (CI, or the dev container), not native Windows.
`python tools/mutation_run.py [--module classifier|automation] [--slice N] [--job ID]` does exactly what the workflow
does (plan, `mutmut run` on the job's mutant globs, collect, check); from Windows run it in the dev container:
`py -3 scripts/devenv.py run -- python tools/mutation_run.py --module classifier`. Install with
`uv sync --locked --only-group mutation` (the unit-test dependencies plus mutmut). `mutmut show <mutant name>` prints
what a mutant changed; `mutmut results` lists the survivors. Settings are `setup.cfg` `[mutmut]` (which files are
mutated; `tools/`, `docs/`, `scripts/` and so on are copied into `mutants/` so the stubbed Home Assistant and the
tests that read repository files work). The unit tests of the planning, floors and waiver logic
(`tests/test_mutation_testing_1972.py`) run in the normal unit tier.

## Common Workflows

### Before Submitting Changes

1. Lint (see [§Linting](DEVELOPMENT.md#linting)).
2. Run `python scripts/test.py unit`. Also run `ha` when you touched lifecycle, listeners, timers or persistence.
3. Do the release bookkeeping, which every PR needs:
   - Bump `VERSION` in `custom_components/climate_advisor/const.py` and `"version"` in `manifest.json`.
   - Add a `CHANGELOG.md` entry.
   - Append one `fix_history.jsonl` entry per issue with
     `python tools/add_fix_entry.py --issue N --version X.Y.Z --title "..." --scope "..." [--user-summary "..."]`.
   - Run `python scripts/test.py unit tests/test_version_sync.py` to check that `const.py` and `manifest.json` match.

   Ordering, version conflicts and GitHub Releases are covered in
   [claude.md, Release Process](../claude.md#release-process-critical--must-follow-this-order).

### Adding a New Module

1. Create the module in `custom_components/climate_advisor/`.
2. Create a matching `tests/test_<module>.py`, using the shared fixtures in `tests/conftest.py` (for example
   `basic_forecast`).
3. If the module imports a new HA submodule, add it to `_HA_MODULES` in `tools/sim_harness/ha_stubs.py`, the single
   stub source for both the unit tier and the harness.
4. Run the full unit tier.
5. New modules must pass strict mypy and reach 95 % coverage from day one (see
   [§Coverage and typing ratchets](DEVELOPMENT.md#coverage-and-typing-ratchets)): run
   `uv run --locked --only-group test-ha python tools/typing_ratchet.py --update` to list it in `.strict-typing`, and
   record its coverage floor with `python tools/coverage_ratchet.py update reports/coverage.json`.

## Troubleshooting

**`ModuleNotFoundError: homeassistant`:** run the tests through `python scripts/test.py unit` from the project root,
so that `tests/conftest.py` installs the stubs. Running a test file in a venv that has neither group installed fails
the same way.
