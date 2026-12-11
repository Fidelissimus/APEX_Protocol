"""Command-line simulator.

Usage::

    python -m apex_protocol list
    python -m apex_protocol demo [SCENARIO ...] [--events]
    python -m apex_protocol chaos [--seeds N] [--payments M]
    python -m apex_protocol timing
"""

from __future__ import annotations

import argparse
import sys

from .config import TimingProfile
from .simulation import SCENARIOS, run_chaos, run_scenario

_OK = "PASS"
_BAD = "FAIL"


def _cmd_list(_: argparse.Namespace) -> int:
    for key, func in SCENARIOS.items():
        doc = func.__name__.replace("scenario_", "").replace("_", " ")
        print(f"  {key:<10} {doc}")
    return 0


def _cmd_demo(args: argparse.Namespace) -> int:
    keys = args.scenarios or list(SCENARIOS)
    unknown = [k for k in keys if k not in SCENARIOS]
    if unknown:
        print(f"unknown scenario(s): {', '.join(unknown)}; try 'list'", file=sys.stderr)
        return 2
    failures = 0
    for key in keys:
        report = run_scenario(key)
        status = _OK if report.passed else _BAD
        failures += not report.passed
        print(f"\n[{status}] {report.key} ({report.failure_class}) - {report.title}")
        for line in report.story:
            print(f"    . {line}")
        if args.events and report.events:
            print("    network:")
            for event in report.events:
                print(f"      {event}")
        for view in report.views:
            print(f"    txn {view.transaction_id[:13]}...  {view.state.value:<11} "
                  f"{view.amount}  code={view.outcome_code or '-'}  POS: \"{view.terminal_display()}\"")
            if args.events:
                for line in view.history:
                    print(f"        {line}")
        for name, ok in report.checks:
            print(f"    {'+' if ok else 'x'} {name}")
        for problem in report.problems:
            print(f"    ! invariant violated: {problem}")
        if args.events and report.balances:
            print("    balances: " + "; ".join(f"{k[-8:]}={v}" for k, v in report.balances.items()))
    print(f"\n{len(keys) - failures}/{len(keys)} scenarios passed")
    return 1 if failures else 0


def _cmd_chaos(args: argparse.Namespace) -> int:
    bad = 0
    for seed in range(args.start, args.start + args.seeds):
        report = run_chaos(seed, args.payments)
        status = _OK if not report.problems else _BAD
        bad += bool(report.problems)
        print(f"[{status}] seed={seed:<4} payments={report.payments} faults={report.faults_injected:<3} "
              f"outcomes={report.outcomes}")
        for problem in report.problems[:10]:
            print(f"    ! {problem}")
    print(f"\n{args.seeds - bad}/{args.seeds} chaos runs kept every invariant")
    return 1 if bad else 0


def _cmd_timing(_: argparse.Namespace) -> int:
    timing = TimingProfile()
    for name, value in vars(timing).items():
        print(f"  {name:<34} {value}")
    print(f"  {'CDP budget B':<34} {timing.cdp_budget():.2f}s")
    problems = timing.violations()
    print("  inequalities (spec 8.2): " + ("all satisfied" if not problems else "; ".join(problems)))
    return 0


def main(argv: list[str] | None = None) -> int:
    """Entry point."""
    parser = argparse.ArgumentParser(prog="apex_protocol", description="APEX v1.1 reference simulator")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="list scenarios").set_defaults(func=_cmd_list)
    demo = sub.add_parser("demo", help="run failure-class scenarios")
    demo.add_argument("scenarios", nargs="*")
    demo.add_argument("--events", action="store_true", help="show network events and state history")
    demo.set_defaults(func=_cmd_demo)
    chaos = sub.add_parser("chaos", help="randomised fault injection with invariant checks")
    chaos.add_argument("--seeds", type=int, default=10)
    chaos.add_argument("--start", type=int, default=1)
    chaos.add_argument("--payments", type=int, default=25)
    chaos.set_defaults(func=_cmd_chaos)
    sub.add_parser("timing", help="show the timing profile and check spec 8.2").set_defaults(func=_cmd_timing)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
