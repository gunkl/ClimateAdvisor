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
| What linting must pass? | The commands CI runs: `tools/validate.py`, `ruff check .` and `ruff format --check .`, each through `uv run --locked --only-group test`. | [§Linting](DEVELOPMENT.md#linting) |
| Which CI checks must pass to merge to `main`? | Branch protection requires `validate-and-test` and `ha-real` (both in `validate.yml`) and `validate` (Hassfest). | [§CI](DEVELOPMENT.md#ci) |
| How do I run the real-Home-Assistant tier, build the house fixture, prove a test fails without the fix, or update snapshots? | `python scripts/test.py ha` (WSL on Windows). Use the `make_house` fixture in `tests_ha/house/`. `scripts/revert_proof.py` proves an escaped-bug test fails on the pre-fix commit. | [Real-HA tier](DEVELOPMENT.md#real-ha-tier-the-house-markers-revert-proof-snapshots-step-2-issue-1127) |
| How do I run the simulator and its goldens? | `python tools/simulate.py` drives the real `AutomationEngine` (single-engine harness, #236). Goldens are locked by `MANIFEST.json`, and only `--sign` after human review changes them. | [§Simulator](DEVELOPMENT.md#simulator) |
| How do I check that background work cannot freeze Home Assistant? | Classify every new executor job in `tests/test_executor_job_registry_1728.py`. Run the loop-lag test with `python3 scripts/test.py ha tests_ha/test_loop_responsiveness_1728.py -n 0 -s -o log_level=WARNING`. Run `python tools/simulate.py --generate 5 --seeds 1 --perf-report` for the CPU report. Issue #1728. | [§Freeze guards](DEVELOPMENT.md#freeze-guards-issue-1728) |
| What does the nightly run, and how do I hear about a failure? | It runs fresh-seed generated days (P1-P7 in four parallel shards, then P8) and the full real-HA tier. Each seed prints its timing and `peak_rss`. When any job fails, `report-failure` files an issue for that failure (label `nightly-failure`; a repeat of the same failure comments on it), and `nightly-autofix.yml` has Claude diagnose it (it reads only the owner's and the nightly bot's text, #1760) and, when it can show a fix, open a draft PR for review. | [§Nightly](DEVELOPMENT.md#nightly) |
| Where do the README's test badges come from? | `badges.yml` runs both tiers with coverage and JUnit XML once a day (07:37 UTC) and by hand; `tools/badges.py` turns the reports and the real-HA ledger into shields.io endpoint JSON on the `badges` branch. The nightly badge is GitHub's workflow status. Issue #1343. | [§Test badges](DEVELOPMENT.md#test-badges) |
| How do I keep a module's coverage from failing the coverage ratchet? | CI job `coverage` combines both tiers' coverage and fails when a module drops below its floor in `tools/coverage_floors.json` (or a new module is under 95 %). Raise floors with `python tools/coverage_ratchet.py update reports/coverage.json`. Issue #1644. | [§Coverage and typing ratchets](DEVELOPMENT.md#coverage-and-typing-ratchets) |
| How do I pass the strict-typing check? | CI job `typing` runs strict mypy (Home Assistant's settings, `[tool.mypy]`); modules in `.strict-typing` must stay clean, newly clean and new modules must be listed. Run `uv run --locked --only-group test-ha python tools/typing_ratchet.py [--update]`. Issue #1645. | [§Coverage and typing ratchets](DEVELOPMENT.md#coverage-and-typing-ratchets) |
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

The `test` group includes `orjson` (Issue #1730): the integration's large stores use `store_json.py`, and Home Assistant core pins orjson in production, but the stubbed unit tier and `tools/simulate.py` (which run under `.venv-test`) need it named. An older `.venv-test` without it fails on import; refresh it.

After editing dependencies, run `uv lock` and commit `uv.lock`. CI and `scripts/test.py` both use `--locked`.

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
| `validate.yml` | `isolated` | Changed unit test files, each alone (`CA_UNIT_WORKERS=4`) | via the gate |
| `validate.yml` | `ha-real` | The gate: passes only when all four `ha-real (K/4)` slices pass | yes |
| `validate.yml` | `ha-real (K/4)` | One quarter of the real-HA tier each (`CA_HA_SHARD=K/4`, `CA_HA_WORKERS=4`, `--durations=15`, 8-minute cap), in parallel, with coverage | via the gate |
| `validate.yml` | `ci-timing` | Warning only (Issue #1745): after every job, `scripts/ci_job_times.sh warn` emits a `::warning::` annotation for any job in the run that finished having used more than 75% of its `timeout-minutes`. Never fails; not required | no |
| `hassfest.yml` | `validate` | Home Assistant's Hassfest | yes |
| `hacs.yml` | `hacs` | HACS validation | no |
| `codeql.yml` | `Analyze (python / javascript-typescript / actions)` | CodeQL code scanning on pushes to `main`, every pull request to `main` (forks included) and weekly. Replaces GitHub's default setup, which did not analyse fork pull requests, so the "protect main" ruleset's code-scanning and code-quality rules could never clear on an outside contribution (#1753). Default setup must stay off (Settings → Code security → CodeQL analysis → Switch to advanced) or GitHub rejects these results | via the ruleset |
| `nightly.yml` | see [§Nightly](DEVELOPMENT.md#nightly) | Scheduled runs | no |
| `nightly-startup-check.yml` | `check` | Every 6 hours: files a `nightly-failure` issue for a scheduled nightly that never started (see [§Nightly](DEVELOPMENT.md#nightly), #1848) | no |
| `ha-compare-weekly.yml` | `compare` | Every golden on FakeHass and on real HA, with a diff report | no |
| `badges.yml` | `unit`, `ha`, `publish` | Both tiers with coverage, then the README badges (see [§Test badges](DEVELOPMENT.md#test-badges)) | no |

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
edits workflows or goldens, or adds AI attribution: the owner reviews the draft and decides. Run it by hand for one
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
badges. `badges.yml` builds them once a day at 07:37 UTC (after the nightly) and by hand, not on every push to `main`: it re-runs both tiers with coverage (about 13 min), and the badges change little between merges. It is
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

- **Flow:** the `unit` and `ha` jobs run `scripts/test.py` with `--cov=custom_components/climate_advisor
  --cov-branch --junitxml=...` (`COVERAGE_FILE` per tier) and upload `reports/`. `publish` writes a coverage JSON per
  tier and a combined one, runs `python tools/badges.py --out badges` and force-pushes the files as a single commit
  to the `badges` branch. The README reads them through `img.shields.io/endpoint`.
- **Honest by design:** a failing test still publishes, and the badge turns red with the failure count. A missing
  report says `unknown` in grey; it never keeps an old green number.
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
