#!/usr/bin/env python3
"""Reproducible offline performance benchmark suite for OmniCLI (Python 3.9 stdlib only)."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
import tracemalloc
from typing import Any, Dict

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def bench_cli_cold_start(runs: int = 8) -> Dict[str, Any]:
    """Measure subprocess startup latency for `bin/omnicli --no-banner --version`."""
    times = []
    iso_home = tempfile.mkdtemp(prefix="omnicli-bench-cli-")
    try:
        env = dict(os.environ, PYTHONPATH=str(REPO_ROOT), OMNICLI_HOME=iso_home)
        exe = sys.executable
        entrypoint = str(REPO_ROOT / "bin" / "omnicli")
        for _ in range(max(1, int(runs))):
            t0 = time.perf_counter()
            subprocess.run(
                [exe, entrypoint, "--no-banner", "--version"],
                cwd=str(REPO_ROOT),
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            times.append((time.perf_counter() - t0) * 1000.0)
        return {
            "runs": len(times),
            "median_ms": round(statistics.median(times), 2),
            "min_ms": round(min(times), 2),
            "max_ms": round(max(times), 2),
        }
    finally:
        shutil.rmtree(iso_home, ignore_errors=True)


def bench_runtime(tmp_root: Path) -> Dict[str, Any]:
    """Measure isolated redaction, ledger scoring, DAG scheduling, status, and log collection."""
    prev_home = os.environ.get("OMNICLI_HOME")
    os.environ["OMNICLI_HOME"] = str(tmp_root / "home")
    try:
        from omnicli import dag, ledger, models, paths, security
        from omnicli.commands import _logs_parse, _status_snapshot

        plain_line = "2026-12-09 INFO worker task=t1 running pytest on module auth and engine ok\n"
        plain_1mb = plain_line * (1_048_576 // len(plain_line))
        t0 = time.perf_counter()
        _ = security.redact_secrets(plain_1mb, redact_paths=True, redact_emails=True, redact_high_entropy=True)
        redact_plain_ms = (time.perf_counter() - t0) * 1000.0

        sec_line = (
            "2026-12-09 run /Users/alice/work/repo/main.py a.user@example.com "
            + ("sk-proj-" + "A" * 30)
            + " Bearer abcdef1234567890xyz\n"
        )
        sec_1mb = sec_line * (1_048_576 // len(sec_line))
        t0 = time.perf_counter()
        _ = security.redact_secrets(sec_1mb, redact_paths=True, redact_emails=True, redact_high_entropy=True)
        redact_secret_ms = (time.perf_counter() - t0) * 1000.0

        dirty = ("\x1b[31mERROR\x1b[0m " + ("x" * 100) + "\r\n") * 8000
        t0 = time.perf_counter()
        _ = security.sanitize_terminal_text(dirty)
        sanitize_ms = (time.perf_counter() - t0) * 1000.0

        paths.skill_outcomes_path().parent.mkdir(parents=True, exist_ok=True)
        paths.skill_outcomes_path().write_text(
            "\n".join(
                json.dumps({
                    "ts": 1_700_000_000.0 + i,
                    "run_dir": "/tmp/proj",
                    "task_id": f"t{i}",
                    "round": 1,
                    "category": ("backend", "frontend", "tests", "devops")[i % 4],
                    "agent": ("a1", "a2", "a3")[i % 3],
                    "status": "done" if i % 5 else "failed",
                    "approved_first_try": (i % 4) != 0,
                    "revisions": i % 3,
                    "workflow_regressions": 1 if (i % 17 == 0) else 0,
                    "duration_sec": 15.0 + (i % 20),
                })
                for i in range(5000)
            ) + "\n",
            encoding="utf-8",
        )
        paths.ledger_path().write_text(
            "\n".join(
                json.dumps({
                    "ts": 1_700_000_000.0 + i,
                    "agent": ("a1", "a2", "a3")[i % 3],
                    "kind": "task",
                    "ok": (i % 9) != 0,
                    "timed_out": (i % 29) == 0,
                    "duration_sec": 5.0,
                })
                for i in range(10000)
            ) + "\n",
            encoding="utf-8",
        )

        tracemalloc.start()
        try:
            t0 = time.perf_counter()
            _ = ledger.skill_rankings(now=1_700_010_000.0)
            rankings_ms = (time.perf_counter() - t0) * 1000.0
            t0 = time.perf_counter()
            _ = ledger.score_candidates(["a1", "a2", "a3"], category="backend", now=1_700_010_000.0)
            score_ms = (time.perf_counter() - t0) * 1000.0
            _cur, peak_bytes = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        steps = [
            models.Step(
                id=f"s{i}",
                name=f"Step {i}",
                cli="echo",
                command=f"echo {i}",
                depends_on=[f"s{i - 1}"] if (i % 10 != 0) else [],
            )
            for i in range(200)
        ]
        t0 = time.perf_counter()
        plan = dag.validate_and_build(steps)
        dag_val_ms = (time.perf_counter() - t0) * 1000.0
        t0 = time.perf_counter()
        res_map, ok_all = dag.run_dag(
            plan,
            lambda st, idx, total, prev_id: models.StepResult(
                step_id=st.id, exit_code=0, stdout="", stderr="", duration_sec=0.0, success=True,
            ),
            parallel=True,
            max_workers=4,
        )
        dag_run_ms = (time.perf_counter() - t0) * 1000.0
        assert ok_all and len(res_map) == 200

        proj_dir = tmp_root / "proj"
        logs_dir = proj_dir / ".omnicli" / "team" / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        for i in range(50):
            (logs_dir / f"t{i}-a{i % 3}-1.md").write_text("line\n" * 50, encoding="utf-8")
            (logs_dir / f"t{i}-a{i % 3}-1.prompt.md").write_text("prompt\n" * 10, encoding="utf-8")
            (logs_dir / f"t{i}-a{i % 3}-1.stderr.log").write_text("err\n" * 5, encoding="utf-8")
        state_obj = {
            "schema_version": 1,
            "goal": "Perf benchmark",
            "project_name": "Perf",
            "lead": "a1",
            "workers": ["a1", "a2", "a3"],
            "phase": "running",
            "tasks": [
                {"id": f"t{i}", "title": f"Task {i}", "assignee": f"a{i % 3}",
                 "status": "done" if i < 40 else "running", "category": "backend"}
                for i in range(50)
            ],
        }
        t0 = time.perf_counter()
        _ = _status_snapshot.build_snapshot(proj_dir, state_obj)
        status_ms = (time.perf_counter() - t0) * 1000.0

        t0 = time.perf_counter()
        parsed = _logs_parse.collect_entries(logs_dir, state=state_obj)
        collect_ms = (time.perf_counter() - t0) * 1000.0
        assert len(parsed) == 50

        return {
            "redact_plain_1mb_ms": round(redact_plain_ms, 2),
            "redact_secret_1mb_ms": round(redact_secret_ms, 2),
            "sanitize_terminal_1mb_ms": round(sanitize_ms, 2),
            "ledger_rankings_5k_10k_ms": round(rankings_ms, 2),
            "ledger_score_candidates_5k_10k_ms": round(score_ms, 2),
            "ledger_peak_kb": round(peak_bytes / 1024.0, 1),
            "dag_validate_200_ms": round(dag_val_ms, 2),
            "dag_run_parallel_200_ms": round(dag_run_ms, 2),
            "status_snapshot_50_tasks_ms": round(status_ms, 2),
            "collect_logs_150_files_ms": round(collect_ms, 2),
        }
    finally:
        if prev_home is None:
            os.environ.pop("OMNICLI_HOME", None)
        else:
            os.environ["OMNICLI_HOME"] = prev_home


def run_benchmarks(cli_runs: int = 8) -> Dict[str, Any]:
    """Run all reproducible offline micro-benchmarks in an isolated temp workspace."""
    tmp = Path(tempfile.mkdtemp(prefix="omnicli-bench-"))
    try:
        return {
            "python_version": sys.version.split()[0],
            "cli_cold_start": bench_cli_cold_start(runs=cli_runs),
            "runtime": bench_runtime(tmp),
        }
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="Run reproducible OmniCLI performance benchmarks")
    parser.add_argument("--runs", type=int, default=8, help="Number of CLI cold-start subprocess samples")
    parser.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    args = parser.parse_args()
    data = run_benchmarks(cli_runs=args.runs)
    if args.json:
        print(json.dumps(data, indent=2))
    else:
        print(f"OmniCLI Benchmarks (Python {data['python_version']}):")
        print(f"  CLI cold start (--version, n={data['cli_cold_start']['runs']}): "
              f"median {data['cli_cold_start']['median_ms']} ms")
        for k, v in data["runtime"].items():
            print(f"  {k}: {v}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
