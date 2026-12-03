"""replay - replay, shrink and report generated days (Issue #1128 I3).

A finding is an ordinary scenario file (``tools/simulations/generated/failures/*.json``, gitignored)
holding the realised events of one generated day.  Replaying it needs no generator:

    python tools/simulate.py --replay-generated tools/simulations/generated/failures/<file>.json
    python -m tools.sim_harness.replay <file> [--shrink]

``shrink`` is a small delta-debugging pass over the recorded events: it keeps removing chunks of
events for as long as the same promise still breaks, so the saved artifact is the short story, not
the whole day.  The replay is open loop (the injections were recorded), so removing an injection
just means the thermostat never heard about it.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import resource
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from tools.sim_harness.generator import (
    FAILURES_DIR,
    PROFILES,
    day_seed_of,
    replay_file,
    replay_scenario,
    run_batch,
    run_day,
    save_finding,
)
from tools.sim_harness.mechanism import fingerprint


def format_hit(h) -> str:
    mech = getattr(h, "mechanism", None)
    tail = f"\n    mechanism={json.dumps(mech, sort_keys=True)}" if mech else ""
    return (
        f"  [{h.severity}] {h.promise} at {h.ts.isoformat()} ({h.step}): {h.detail}  evidence={dict(h.evidence)}{tail}"
    )


def _hits_promise(scenario: dict, promise: str) -> bool:
    return any(h.promise == promise for h in replay_scenario(scenario).hard)


def shrink(scenario: dict, promise: str, *, max_runs: int = 150) -> dict:
    """Return a smaller scenario that still breaks ``promise`` (best effort, bounded by ``max_runs``)."""
    report = replay_scenario(scenario)
    hit = next((h for h in report.hard if h.promise == promise), None)
    if hit is None:
        return scenario
    # 1. Nothing after the hit can have caused it.
    cut = hit.ts + timedelta(minutes=5)

    def t_of(ev: dict) -> datetime:
        return datetime.fromisoformat(ev["time"]).replace(tzinfo=UTC)

    events = [e for e in scenario["events"] if t_of(e) <= cut]
    runs = 0

    def holds(candidate: list[dict]) -> bool:
        nonlocal runs
        runs += 1
        return bool(candidate) and _hits_promise({**scenario, "events": candidate}, promise)

    if not holds(events):
        events = list(scenario["events"])
    # 2. ddmin-lite over contiguous chunks.
    n = 2
    while len(events) >= 2 and runs < max_runs:
        size = max(1, len(events) // n)
        removed_any = False
        i = 0
        while i < len(events) and runs < max_runs:
            trial = events[:i] + events[i + size :]
            if holds(trial):
                events = trial
                removed_any = True
            else:
                i += size
        if not removed_any:
            if size == 1:
                break
            n = min(len(events), n * 2)
    shrunk = {**scenario, "events": events}
    gen = dict(shrunk.get("generated", {}))
    gen["shrunk"] = {"from_events": len(scenario["events"]), "to_events": len(events), "runs": runs}
    shrunk["generated"] = gen
    return shrunk


def _quiet() -> None:
    logging.disable(logging.CRITICAL)


def cli_replay(path: str, *, do_shrink: bool = False) -> int:
    """Replay one saved day; exit 1 when a hard promise breaks."""
    _quiet()
    p = Path(path)
    scenario = json.loads(p.read_text(encoding="utf-8"))
    gen = scenario.get("generated", {})
    print(f"Replaying {p.name} (day_seed={gen.get('day_seed')}, {len(scenario['events'])} events)")
    report = replay_file(p)
    for h in report.hard:
        print(format_hit(h))
    for h in report.warnings:
        print(format_hit(h))
    if not report.hard:
        print("  no hard promise broken")
    if do_shrink and report.hard:
        target = report.hard[0].promise
        small = shrink(scenario, target)
        out = p.with_name(p.stem + "_shrunk.json")
        out.write_text(json.dumps(small, indent=1), encoding="utf-8")
        info = small["generated"]["shrunk"]
        print(f"  shrunk {info['from_events']} -> {info['to_events']} events ({info['runs']} runs): {out}")
    return 1 if report.hard else 0


def cli_generate_day(day_seed: int, profile: str, *, save: bool = False, emitter_tau_h: float | None = None) -> int:
    """Generate and judge one day by its seed (the one-command repro for a seed)."""
    _quiet()
    rec = run_day(day_seed, profile, emitter_tau_h=emitter_tau_h)
    print(
        f"day_seed={day_seed} profile={profile} unit={rec.plan.unit} high={rec.plan.forecast['high']}F "
        f"events={len(rec.scenario['events'])} {rec.seconds:.2f}s"
    )
    for h in rec.report.hard + rec.report.warnings:
        print(format_hit(h))
    if not rec.report.hard:
        print("  no hard promise broken")
    if save or rec.report.hard:
        print(f"  saved: {save_finding(rec)}")
    return 1 if rec.report.hard else 0


def _peak_rss_mb() -> int:
    """Peak resident memory of this process (Issue #1278: a per-day leak killed the nightly runner
    with no output; printing the peak after each master seed makes growth visible run to run)."""
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024


def cli_generate(
    master_seeds: list[int],
    days: int,
    profile: str,
    *,
    save: bool = True,
    ledger_path: str | None = None,
    issue_state: str = "offline",
    issue_state_file: str | None = None,
    hits_out: str | None = None,
    defer_stale: bool = False,
    emitter_tau_h: float | None = None,
) -> int:
    """Run ``days`` generated days for each master seed; exit 1 if any hard promise broke or any day crashed.

    Issue #1740 (the nightly runs this in 4 shards, each a subset of the master seeds): ``hits_out`` writes this run's
    hard hits as JSON for ``cli_judge_hits``, and ``defer_stale`` leaves the ledger's stale-entry verdict to that
    merge (a shard that did not reach an entry's hit must not call it stale).

    Issue #1153: with ``ledger_path`` the hard hits are judged against the strict nightly waiver ledger
    (``nightly_ledger.py``).  A hit a live entry covers is reported, not failed; an unlisted hit, an
    expired / closed / stale / ambiguous entry fails the run."""
    _quiet()
    bad = 0
    crashed = 0
    all_hits: list[tuple[int, object]] = []
    for ms in master_seeds:
        res = run_batch(ms, days, profile, save_dir=FAILURES_DIR if save else None, emitter_tau_h=emitter_tau_h)
        s = res.to_summary()
        print(
            f"master_seed={ms}: {res.days} days in {res.seconds:.1f}s ({s['mean_seconds_per_day']}s/day), "
            f"hard={s['hits_by_promise'] or 'none'}, warnings={s['warnings_by_promise'] or 'none'}, "
            f"excused={s['excused_by_promise'] or 'none'}, peak_rss={_peak_rss_mb()}MB"
        )
        for promise, rows in res.hits.items():
            for ds, h in rows[:3]:
                print(f"  {promise} day_seed={ds}: {h.detail}")
                print(f"    replay: python tools/simulate.py --generate-day {ds} --profile {profile}")
        if res.errors:
            print(f"  {len(res.errors)} day(s) raised, first: {res.errors[0]}")
        if res.callback_error_days:
            first = res.callback_error_days[:5]
            print(f"  {len(res.callback_error_days)} day(s) logged a Climate Advisor exception: {first}")
        # A day that crashed or logged an exception was not judged at all: never report it as green.
        crashed += len(res.errors) + len(res.callback_error_days)
        bad += sum(len(v) for v in res.hits.values())
        all_hits.extend(row for rows in res.hits.values() for row in rows)
    if all_hits:
        print("hard hits by mechanism (a waiver matches on these fields, never on a seed):")
        groups: dict[tuple[str, str], int] = {}
        for _, h in all_hits:
            k = (h.promise, fingerprint(getattr(h, "mechanism", None)))
            groups[k] = groups.get(k, 0) + 1
        for (promise, fp), n in sorted(groups.items(), key=lambda kv: -kv[1])[:10]:
            print(f"  {n:4d} x {promise}: {fp}")
    if hits_out:
        write_hits(all_hits, hits_out)
    if ledger_path is None:
        return 1 if (bad or crashed) else 0
    return judge_with_ledger(all_hits, ledger_path, issue_state, issue_state_file, crashed, check_stale=not defer_stale)


def write_hits(all_hits: list[tuple[int, object]], path: str) -> None:
    """Issue #1740: save the hard hits a ledger needs (day seed, promise, mechanism, detail) as JSON."""
    rows = [
        {"day_seed": ds, "promise": h.promise, "mechanism": getattr(h, "mechanism", None), "detail": h.detail}  # type: ignore[attr-defined]
        for ds, h in all_hits
    ]
    Path(path).write_text(json.dumps({"hits": rows}, sort_keys=True), encoding="utf-8")


def cli_judge_hits(
    files: list[str],
    ledger_path: str,
    issue_state: str = "offline",
    issue_state_file: str | None = None,
) -> int:
    """Issue #1740: judge the UNION of several shards' saved hits against the ledger, stale check included.

    Fails (1) on a missing or unreadable file, so a lost shard file can never turn into a green verdict."""
    all_hits: list[tuple[int, object]] = []
    for f in files:
        try:
            rows = json.loads(Path(f).read_text(encoding="utf-8"))["hits"]
        except (OSError, ValueError, KeyError, TypeError) as exc:
            print(f"cannot read hits file {f}: {type(exc).__name__}: {exc}")
            return 1
        all_hits.extend(
            (
                int(r["day_seed"]),
                SimpleNamespace(promise=r["promise"], mechanism=r["mechanism"], detail=r["detail"]),
            )
            for r in rows
        )
    print(f"merged {len(all_hits)} hard hit(s) from {len(files)} shard file(s)")
    return judge_with_ledger(all_hits, ledger_path, issue_state, issue_state_file, 0)


def judge_with_ledger(
    all_hits: list[tuple[int, object]],
    ledger_path: str,
    issue_state: str,
    issue_state_file: str | None,
    crashed: int,
    *,
    today: date | None = None,
    check_stale: bool = True,
) -> int:
    """Apply the nightly waiver ledger to a whole run and print the verdict; 1 = red."""
    from custom_components.climate_advisor.invariant_watchdog import PROMISES  # noqa: PLC0415
    from tools.sim_harness import nightly_ledger as nl  # noqa: PLC0415

    ledger = nl.load_ledger(Path(ledger_path), promise_keys=[p.key for p in PROMISES])
    states = nl.issue_states_from_args(
        issue_state,
        state_file=issue_state_file,
        repo=os.environ.get("GITHUB_REPOSITORY"),
        token=os.environ.get("GITHUB_TOKEN"),
    )
    ev = nl.evaluate(
        all_hits, ledger, today=today or datetime.now(UTC).date(), issue_states=states, check_stale=check_stale
    )
    print(f"waiver ledger {ledger_path}: {len(ledger)} entries, issue state={issue_state}")
    for line in nl.format_evaluation(ev, ledger):
        print(line)
    for ds, h in ev.unwaived[:10]:
        print(f"  UNWAIVED {h.promise} day_seed={ds}: {h.detail}")
        print(f"    mechanism={json.dumps(getattr(h, 'mechanism', None), sort_keys=True)}")
    if ev.unwaived:
        print(f"  {len(ev.unwaived)} hard hit(s) are not covered by a live waiver")
    return 0 if (ev.clean and not crashed) else 1


EMITTER_TAU_HELP = (
    "Issue #1775: model a radiator / underfloor home (heating charges a first-order emitter with this time constant in "
    "hours, so the room keeps warming after the heat stops); with --generate / --generate-day. Default: forced air"
)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Replay or generate household days")
    ap.add_argument("file", nargs="?", help="saved generated-day scenario to replay")
    ap.add_argument("--shrink", action="store_true")
    ap.add_argument("--generate-day", type=int, metavar="DAY_SEED")
    ap.add_argument("--generate", type=int, metavar="N", help="days per master seed")
    ap.add_argument("--seeds", type=int, nargs="+", default=[1])
    ap.add_argument("--profile", choices=PROFILES, default="coordinator")
    ap.add_argument("--waiver-ledger", metavar="PATH", help="Issue #1153: judge --generate hits against this ledger")
    ap.add_argument("--issue-state", choices=("github", "offline"), default="offline")
    ap.add_argument("--issue-state-file", metavar="PATH", help="offline: JSON {issue: open|closed}")
    ap.add_argument("--emitter-tau-h", type=float, metavar="HOURS", help=EMITTER_TAU_HELP)
    args = ap.parse_args(argv)
    if args.file:
        return cli_replay(args.file, do_shrink=args.shrink)
    if args.generate_day is not None:
        return cli_generate_day(args.generate_day, args.profile, emitter_tau_h=args.emitter_tau_h)
    if args.generate:
        return cli_generate(
            args.seeds,
            args.generate,
            args.profile,
            ledger_path=args.waiver_ledger,
            issue_state=args.issue_state,
            issue_state_file=args.issue_state_file,
            emitter_tau_h=args.emitter_tau_h,
        )
    ap.print_help()
    return 0


__all__ = ["cli_generate", "cli_generate_day", "cli_replay", "day_seed_of", "main", "shrink"]

if __name__ == "__main__":
    sys.exit(main())
