#!/usr/bin/env python3
"""Measure Python 3.9 stdlib line coverage for OmniCLI without external dependencies."""

from __future__ import annotations

import argparse
import contextlib
import dis
import io
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import trace
import types
import unittest
from typing import Dict, List, Set

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

CRITICAL_MODULES = (
    "omnicli/security.py",
    "omnicli/safecmd.py",
    "omnicli/runtime_proc.py",
    "omnicli/dag.py",
    "omnicli/storage.py",
    "omnicli/context.py",
    "omnicli/engine.py",
    "omnicli/ledger.py",
    "omnicli/evals.py",
    "omnicli/settings.py",
    "omnicli/profiles.py",
    "omnicli/runs.py",
    "omnicli/budgets.py",
    "omnicli/conductor_tasks.py",
    "omnicli/conductor_execution.py",
    "omnicli/conductor_git.py",
    "omnicli/conductor.py",
    "omnicli/agents.py",
)


def _executable_lines(path: Path) -> Set[int]:
    """Return all executable source line numbers via bytecode dis.findlinestarts."""
    source = path.read_text(encoding="utf-8")
    code = compile(source, str(path), "exec")
    lines: Set[int] = set()
    stack = [code]
    while stack:
        co = stack.pop()
        for _offset, lineno in dis.findlinestarts(co):
            if lineno and lineno > 0:
                lines.add(lineno)
        for const in co.co_consts:
            if isinstance(const, types.CodeType):
                stack.append(const)
    return lines


def _compress_ranges(nums: List[int]) -> List[str]:
    if not nums:
        return []
    out: List[str] = []
    start = prev = nums[0]
    for n in nums[1:]:
        if n == prev + 1:
            prev = n
        else:
            out.append(str(start) if start == prev else f"{start}-{prev}")
            start = prev = n
    out.append(str(start) if start == prev else f"{start}-{prev}")
    return out


def measure(pattern: str = "test_*.py") -> Dict:
    """Run unittest suite under stdlib trace (including worker threads) and compute coverage."""
    prev_home = os.environ.get("OMNICLI_HOME")
    tmp_home = tempfile.mkdtemp(prefix="omnicli-cov-home-")
    prev_thread_trace = threading.gettrace() if hasattr(threading, "gettrace") else None
    stream = io.StringIO()
    tracer = trace.Trace(count=1, trace=0, ignoredirs=[sys.prefix, sys.exec_prefix])
    omnicli_root = (REPO_ROOT / "omnicli").resolve()
    py_files = sorted(omnicli_root.rglob("*.py"))
    exec_map: Dict[str, Set[int]] = {}

    try:
        os.environ["OMNICLI_HOME"] = tmp_home
        for p in py_files:
            exec_map[str(p.resolve())] = _executable_lines(p)

        def _discover_and_run():
            loader = unittest.TestLoader()
            suite = loader.discover(str(REPO_ROOT / "tests"), pattern=pattern)
            runner = unittest.TextTestRunner(stream=stream, verbosity=1)
            with contextlib.redirect_stdout(stream), contextlib.redirect_stderr(stream):
                return runner.run(suite)

        threading.settrace(tracer.globaltrace)
        result = tracer.runfunc(_discover_and_run)
        if not result.wasSuccessful():
            sys.stderr.write(stream.getvalue() + "\n")
    finally:
        threading.settrace(prev_thread_trace)
        shutil.rmtree(tmp_home, ignore_errors=True)
        if prev_home is None:
            os.environ.pop("OMNICLI_HOME", None)
        else:
            os.environ["OMNICLI_HOME"] = prev_home

    results = tracer.results()
    hits_by_file: Dict[str, Set[int]] = {}
    for (fname, lineno), count in results.counts.items():
        if count <= 0:
            continue
        try:
            canon = str(Path(fname).resolve())
        except OSError:
            continue
        if canon in exec_map:
            hits_by_file.setdefault(canon, set()).add(lineno)

    modules: List[Dict] = []
    tot_exec = 0
    tot_hit = 0
    crit_exec = 0
    crit_hit = 0
    crit_set = set(CRITICAL_MODULES)
    for p in py_files:
        canon = str(p.resolve())
        rel = p.relative_to(REPO_ROOT).as_posix()
        ex = exec_map[canon]
        hits = hits_by_file.get(canon, set()) & ex
        missed = sorted(ex - hits)
        n_ex = len(ex)
        n_hit = len(hits)
        pct = round((100.0 * n_hit / n_ex), 1) if n_ex else 100.0
        tot_exec += n_ex
        tot_hit += n_hit
        if rel in crit_set:
            crit_exec += n_ex
            crit_hit += n_hit
        modules.append({
            "module": rel,
            "critical": rel in crit_set,
            "exec_lines": n_ex,
            "hit_lines": n_hit,
            "pct": pct,
            "missed_ranges": _compress_ranges(missed)[:12],
        })

    return {
        "tests_run": result.testsRun,
        "tests_ok": result.wasSuccessful(),
        "failures": len(result.failures),
        "errors": len(result.errors),
        "skipped": len(result.skipped),
        "overall_pct": round((100.0 * tot_hit / tot_exec), 1) if tot_exec else 100.0,
        "critical_pct": round((100.0 * crit_hit / crit_exec), 1) if crit_exec else 100.0,
        "total_exec_lines": tot_exec,
        "total_hit_lines": tot_hit,
        "critical_exec_lines": crit_exec,
        "critical_hit_lines": crit_hit,
        "modules": modules,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Measure OmniCLI line coverage via stdlib trace")
    parser.add_argument("--pattern", default="test_*.py", help="unittest filename pattern")
    parser.add_argument("--json", action="store_true", help="Print JSON output")
    parser.add_argument("--critical-only", action="store_true", help="Show only critical modules")
    args = parser.parse_args()
    data = measure(pattern=args.pattern)
    if args.json:
        if args.critical_only:
            data["modules"] = [m for m in data["modules"] if m["critical"]]
        print(json.dumps(data, indent=2))
    else:
        print(
            f"Tests: {data['tests_run']} ran, ok={data['tests_ok']} "
            f"(F={data['failures']}, E={data['errors']}, S={data['skipped']})"
        )
        print(f"Overall Coverage: {data['overall_pct']}% ({data['total_hit_lines']}/{data['total_exec_lines']})")
        print(f"Critical Modules: {data['critical_pct']}% ({data['critical_hit_lines']}/{data['critical_exec_lines']})")
        print("")
        for m in data["modules"]:
            if args.critical_only and not m["critical"]:
                continue
            tag = "*" if m["critical"] else " "
            miss = ", ".join(m["missed_ranges"]) if m["missed_ranges"] else "-"
            print(f"{tag} {m['module']:38s} {m['hit_lines']:4d}/{m['exec_lines']:4d} ({m['pct']:5.1f}%)  miss: {miss}")
    return 0 if data["tests_ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
