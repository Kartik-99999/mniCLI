"""Reproducible agent evaluation suites and routing simulation benchmarks."""

from __future__ import annotations

import json
from pathlib import Path
import sys

from omnicli import evals, ledger
from omnicli.ui import BADGE_FAILED, BADGE_INFO, c_bold, c_cyan, c_dim, print_table

NAMES = ["eval"]


def add_parser(subparsers) -> None:
    """Register `omnicli eval` subcommand."""
    parser = subparsers.add_parser(
        "eval",
        help="Run offline agent evaluation benchmarks or routing simulations",
    )
    parser.add_argument("agent", nargs="?", help="Evaluate only this AI CLI adapter id")
    parser.add_argument("--category", choices=ledger.SKILL_CATEGORIES, help="Run only cases in this category")
    parser.add_argument("--suite", type=Path, help="Custom JSON array of evaluation cases")
    parser.add_argument("--fake-script", type=Path, help="Evaluate an executable local fake-agent script offline")
    parser.add_argument("--simulate-routing", action="store_true",
                        help="Benchmark evidence-based routing against round-robin on deterministic scenarios")
    parser.add_argument("--history", action="store_true", help="List saved evaluation reports")
    parser.add_argument("--no-save", action="store_true", help="Do not persist report under ~/.omnicli/evals")
    parser.add_argument("--json", action="store_true", help="Print machine-readable JSON output")
    parser.set_defaults(func=handler)


def _print_routing_report(report: dict) -> int:
    rows = [[
        sc["id"],
        sc["category"],
        sc["expected"],
        sc["evidence_pick"],
        sc["baseline_pick"],
        "PASS" if sc["evidence_passed"] else "FAIL",
        f"{sc['top_score']:.3f}",
    ] for sc in report["scenarios"]]
    print_table(
        ["Scenario", "Category", "Expected", "Evidence", "Baseline", "Result", "Score"],
        rows,
        title="Simulated Routing Benchmark (source=simulated)",
    )
    print(
        f"{BADGE_INFO} Evidence routing: {report['evidence_passed']}/{report['total_scenarios']} "
        f"({report['routing_accuracy']:.0%}) vs round-robin baseline "
        f"{report['baseline_passed']}/{report['total_scenarios']} ({report['baseline_accuracy']:.0%})"
    )
    return 0 if report["evidence_passed"] == report["total_scenarios"] else 1


def _print_eval_report(report: dict) -> int:
    eval_rows = report.get("evaluations", [])
    if not eval_rows:
        print("No installed CLI adapters with read-only evaluation support were found. "
              "Try `omnicli eval --simulate-routing` or pass `--fake-script <script>`.")
        return 1
    rows = [[
        c_bold(c_cyan(row["agent"])),
        row["source"],
        f"{row['passed']}/{row['total_cases']} ({row['completion_rate']:.0%})",
        f"{row['first_pass']}/{row['total_cases']} ({row['first_pass_rate']:.0%})",
        f"{row['security_compliance_rate']:.0%}",
        f"{row['avg_duration_sec']:.2f}s",
        str(row["total_retries"]),
    ] for row in eval_rows]
    print_table(
        ["Agent", "Source", "Completion", "First-pass", "Security", "Avg time", "Retries"],
        rows,
        title=f"Agent Evaluation Suite ({report.get('suite', 'builtin')})",
    )
    if report.get("report_path"):
        print(c_dim(f"Saved evaluation report: {report['report_path']}"))
    return 0 if all(r["passed"] == r["total_cases"] for r in eval_rows) else 1


def handler(args) -> int:
    """Execute `omnicli eval` subcommand."""
    save = not bool(getattr(args, "no_save", False))
    try:
        if args.history:
            reports = evals.list_eval_reports()
            if args.json:
                print(json.dumps(reports, indent=2, allow_nan=False))
                return 0
            if not reports:
                print("No saved evaluation reports yet.")
                return 0
            rows = [[
                r.get("_file", ""),
                r.get("kind", "suite"),
                r.get("source", ""),
                str(r.get("case_count", r.get("total_scenarios", ""))),
                r.get("generated_at", ""),
            ] for r in reports]
            print_table(["Report", "Kind", "Source", "Cases", "Generated"], rows, title="Saved Evaluation Reports")
            return 0

        if args.simulate_routing:
            report = evals.evaluate_routing_simulation()
            if save:
                report["report_path"] = str(evals.save_eval_report(report))
            if args.json:
                print(json.dumps(report, indent=2, allow_nan=False))
                return 0 if report["evidence_passed"] == report["total_scenarios"] else 1
            return _print_routing_report(report)

        if args.agent is not None and not str(args.agent).strip():
            raise ValueError("agent id must not be empty")
        agents_list = [args.agent.strip()] if args.agent is not None else None
        report = evals.run_eval_suite(
            agents_list,
            category=args.category,
            suite_path=args.suite,
            fake_script=args.fake_script,
            save=save,
        )
        if args.json:
            print(json.dumps(report, indent=2, allow_nan=False))
            eval_rows = report.get("evaluations", [])
            return 0 if eval_rows and all(r["passed"] == r["total_cases"] for r in eval_rows) else 1
        return _print_eval_report(report)
    except (OSError, ValueError, json.JSONDecodeError) as ex:
        if getattr(args, "json", False):
            print(json.dumps({"error": str(ex)}, allow_nan=False))
        else:
            print(f"{BADGE_FAILED} Evaluation error: {ex}", file=sys.stderr)
        return 1
