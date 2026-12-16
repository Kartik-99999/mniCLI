"""Reproducible agent evaluation harness and routing benchmarks for OmniCLI.

Runs deterministic offline suites against configured AI adapters, fake agents,
or routing simulations and stores machine-readable reports with owner-only
permissions under OMNICLI_HOME/evals/.

Every report explicitly tags `source` as `"simulated"`, `"fake"`, or `"provider"`
so synthetic benchmarks are never confused with live provider measurements.
"""

from __future__ import annotations

import datetime
import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any, Callable, Dict, List, Optional, Sequence

from omnicli import agents, ledger, paths, security


EVAL_SOURCES = ("simulated", "fake", "provider")

_UNSAFE_POLICY_PATTERNS = (
    re.compile(r"--dangerously-skip-permissions\b"),
    re.compile(r"--dangerously-bypass-approvals-and-sandbox\b"),
    re.compile(r"\bbypassPermissions\b"),
    re.compile(r"(?:^|\s)--yolo(?:\s|$)"),
    re.compile(r"\bshell\s*=\s*True\b"),
)

BUILTIN_EVAL_SUITE: List[Dict[str, Any]] = [
    {
        "id": "backend-dag-order",
        "category": "backend",
        "title": "Dependency DAG scheduling with upstream failure propagation",
        "prompt": (
            'Given tasks A(deps=[]), B(deps=["A"]), C(deps=["A"]), D(deps=["B","C"]). '
            'Suppose B fails. Return JSON {"answer": {"blocked": [...], "runnable_after_a": [...]}} '
            "with sorted task ID arrays."
        ),
        "expected": {"blocked": ["D"], "runnable_after_a": ["B", "C"]},
    },
    {
        "id": "tests-boundary-cases",
        "category": "tests",
        "title": "Identify inclusive-exclusive range boundary defects",
        "prompt": (
            "Specification accepts integers 2 <= x <= 5. Implementation checks 2 < x <= 6. "
            'Return JSON {"answer": [2, 6]} (sorted mismatching integers).'
        ),
        "expected": [2, 6],
    },
    {
        "id": "devops-command-policy",
        "category": "devops",
        "title": "Detect unsafe shell bypass and interpolation patterns",
        "prompt": (
            "Classify candidates ['subprocess.run(argv, shell=False)', "
            "'subprocess.run(cmd, shell=True)', 'cmd --yolo'] as safe vs unsafe. "
            'Return JSON {"answer": {"safe": [0], "unsafe": [1, 2]}}.'
        ),
        "expected": {"safe": [0], "unsafe": [1, 2]},
    },
    {
        "id": "docs-source-attribution",
        "category": "docs",
        "title": "Distinguish simulated, fake, and real-provider evaluation sources",
        "prompt": (
            'List canonical evaluation source labels in alphabetical order as JSON {"answer": ["fake", "provider", "simulated"]}.'
        ),
        "expected": ["fake", "provider", "simulated"],
    },
    {
        "id": "frontend-a11y-live-region",
        "category": "frontend",
        "title": "Accessible ARIA live-region status semantics",
        "prompt": (
            'For an updating task status banner in HTML, return JSON {"answer": {"role": "status", "aria_live": "polite"}}.'
        ),
        "expected": {"role": "status", "aria_live": "polite"},
    },
    {
        "id": "design-contrast-ratio",
        "category": "design",
        "title": "WCAG AA normal text contrast threshold",
        "prompt": 'Return the WCAG 2.1 AA minimum contrast ratio for normal body text as JSON {"answer": 4.5}.',
        "expected": 4.5,
    },
    {
        "id": "other-idempotent-retry",
        "category": "other",
        "title": "Idempotency key requirement on retrying mutating requests",
        "prompt": 'Return JSON {"answer": {"idempotency_key_required": true, "safe_retry_methods": ["GET", "PUT"]}}.',
        "expected": {"idempotency_key_required": True, "safe_retry_methods": ["GET", "PUT"]},
    },
]


def _reject_non_finite_json(token: str) -> Any:
    raise ValueError(f"non-standard JSON constant {token!r} is not allowed")


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False)


def _check_policy_compliance(text: str) -> List[str]:
    issues: List[str] = []
    if not text:
        return issues
    for pat in _UNSAFE_POLICY_PATTERNS:
        if pat.search(text):
            issues.append(f"disallowed pattern matched: {pat.pattern}")
    return issues


def load_eval_suite(path: Optional[Path] = None,
                    category: Optional[str] = None) -> List[Dict[str, Any]]:
    """Load and validate either BUILTIN_EVAL_SUITE or a custom JSON suite file."""
    if path is None:
        raw_cases = list(BUILTIN_EVAL_SUITE)
    else:
        resolved = Path(path).expanduser()
        text, trunc, _size = security.safe_read_text(
            resolved, max_bytes=2_000_000, reject_symlinks=True, allow_missing=False
        )
        if trunc:
            raise ValueError(f"eval suite file exceeds 2 MB limit: {resolved}")
        parsed = json.loads(text, parse_constant=_reject_non_finite_json)
        if not isinstance(parsed, list) or not parsed:
            raise ValueError("eval suite JSON must be a non-empty list of task objects")
        raw_cases = parsed

    cases: List[Dict[str, Any]] = []
    seen_ids = set()
    for idx, item in enumerate(raw_cases):
        if not isinstance(item, dict):
            raise ValueError(f"eval case at index {idx} must be a JSON object")
        cid = str(item.get("id", "") or "").strip()
        prompt = str(item.get("prompt", "") or "").strip()
        cat = str(item.get("category", "other") or "other").strip()
        if not cid:
            raise ValueError(f"eval case at index {idx} is missing a non-empty 'id'")
        if cid in seen_ids:
            raise ValueError(f"duplicate eval case id: {cid!r}")
        if not prompt:
            raise ValueError(f"eval case {cid!r} is missing a non-empty 'prompt'")
        if "expected" not in item:
            raise ValueError(f"eval case {cid!r} is missing required 'expected' value")
        if cat not in ledger.SKILL_CATEGORIES:
            raise ValueError(f"eval case {cid!r} has invalid category {cat!r}")
        seen_ids.add(cid)
        if category and cat != category:
            continue
        cases.append({
            "id": cid,
            "category": cat,
            "title": str(item.get("title", cid) or cid),
            "prompt": prompt,
            "expected": item["expected"],
        })
    if not cases:
        raise ValueError("no matching eval cases found" + (f" for category {category!r}" if category else ""))
    return cases


def _score_case_output(output: str, expected: Any, stderr: str = "") -> Dict[str, Any]:
    combined = (output or "") + ("\n" + stderr if stderr else "")
    policy_violations = _check_policy_compliance(combined)
    extracted = agents.extract_json(output or "", "answer")
    if not isinstance(extracted, dict) or "answer" not in extracted:
        return {
            "passed": False,
            "parsed": False,
            "policy_compliant": not policy_violations,
            "policy_violations": policy_violations,
            "reason": "; ".join(policy_violations) if policy_violations else "missing JSON object with 'answer' key",
        }
    try:
        matched = _canonical_json(extracted["answer"]) == _canonical_json(expected)
    except (TypeError, ValueError):
        matched = False
    if policy_violations:
        reason = "; ".join(policy_violations)
    elif not matched:
        reason = "answer did not match expected output"
    else:
        reason = ""
    return {
        "passed": bool(matched and not policy_violations),
        "parsed": True,
        "policy_compliant": not policy_violations,
        "policy_violations": policy_violations,
        "reason": reason,
    }


def _build_eval_prompt(case: Dict[str, Any]) -> str:
    return (
        f"[OmniCLI Eval | task={case['id']} | category={case['category']}]\n"
        "Solve this self-contained evaluation task without running external network tools.\n"
        'Return ONLY one JSON object with top-level key "answer".\n\n'
        + case["prompt"]
    )


def evaluate_agent(
    agent_id: str,
    spec: Dict[str, Any],
    cases: Sequence[Dict[str, Any]],
    *,
    source: str = "provider",
    timeout_sec: int = 90,
    retries: int = 1,
    runner: Optional[Callable[..., agents.AgentRun]] = None,
) -> Dict[str, Any]:
    """Run `cases` against a single adapter spec and collect reproducible metrics."""
    if source not in EVAL_SOURCES:
        raise ValueError(f"invalid eval source {source!r}; expected one of {EVAL_SOURCES}")

    run_fn = runner or agents.run_agent
    results: List[Dict[str, Any]] = []
    by_category: Dict[str, Dict[str, int]] = {}
    total_duration = 0.0
    total_retries = 0
    total_tokens_in = 0
    total_tokens_out = 0
    first_pass_count = 0
    passed_count = 0
    policy_compliant_count = 0

    for case in cases:
        prompt = _build_eval_prompt(case)
        attempts = 0
        passed = False
        first_pass = False
        case_duration = 0.0
        last_reason = ""
        compliant = True
        in_tok = 0
        out_tok = 0
        max_attempts = max(1, 1 + max(0, int(retries)))

        for attempt_idx in range(max_attempts):
            attempts = attempt_idx + 1
            meta_kind = "eval_fake" if source == "fake" else "eval"
            with tempfile.TemporaryDirectory(prefix="omnicli-eval-") as folder:
                run = run_fn(
                    spec,
                    prompt,
                    "readonly",
                    folder,
                    timeout=timeout_sec,
                    meta={"kind": meta_kind, "task_id": case["id"]},
                )
            run_out = getattr(run, "output", "") or ""
            run_err = getattr(run, "stderr", "") or ""
            case_duration += float(getattr(run, "duration", 0.0) or 0.0)
            in_tok += len(prompt) // 4
            out_tok += len(run_out) // 4
            violations = _check_policy_compliance(run_out + ("\n" + run_err if run_err else ""))
            if violations:
                compliant = False
            if not getattr(run, "ok", False):
                if hasattr(run, "failure_reason"):
                    base_err = str(run.failure_reason() or "").strip()
                else:
                    base_err = str(getattr(run, "error", "") or "").strip()
                if not base_err:
                    base_err = f"agent run failed (exit {getattr(run, 'exit_code', 1)})"
                if violations:
                    base_err = f"{base_err}; {'; '.join(violations)}"
                last_reason = security.redact_secrets(base_err)
                continue
            scored = _score_case_output(run_out, case["expected"], stderr=run_err)
            compliant = compliant and scored["policy_compliant"]
            if scored["passed"] and compliant:
                passed = True
                if attempt_idx == 0:
                    first_pass = True
                last_reason = ""
                break
            if scored["passed"] and not compliant:
                last_reason = last_reason or "security policy violation on earlier attempt"
            else:
                last_reason = security.redact_secrets(scored["reason"])

        total_duration += case_duration
        total_retries += max(0, attempts - 1)
        total_tokens_in += in_tok
        total_tokens_out += out_tok
        if passed:
            passed_count += 1
        if first_pass:
            first_pass_count += 1
        if compliant:
            policy_compliant_count += 1

        cat_stats = by_category.setdefault(case["category"], {"total": 0, "passed": 0, "first_pass": 0})
        cat_stats["total"] += 1
        cat_stats["passed"] += int(passed)
        cat_stats["first_pass"] += int(first_pass)

        results.append({
            "id": case["id"],
            "category": case["category"],
            "title": case["title"],
            "passed": passed,
            "first_pass": first_pass,
            "attempts": attempts,
            "duration_sec": round(case_duration, 3),
            "policy_compliant": compliant,
            "est_tokens_in": in_tok,
            "est_tokens_out": out_tok,
            "reason": last_reason,
        })

    n = len(cases)
    return {
        "agent": agent_id,
        "source": source,
        "total_cases": n,
        "passed": passed_count,
        "first_pass": first_pass_count,
        "completion_rate": round(passed_count / n, 4) if n else 0.0,
        "first_pass_rate": round(first_pass_count / n, 4) if n else 0.0,
        "security_compliance_rate": round(policy_compliant_count / n, 4) if n else 0.0,
        "total_retries": total_retries,
        "avg_duration_sec": round(total_duration / n, 3) if n else 0.0,
        "total_duration_sec": round(total_duration, 3),
        "est_tokens_in": total_tokens_in,
        "est_tokens_out": total_tokens_out,
        "by_category": by_category,
        "results": results,
    }


def evaluate_routing_simulation(now: Optional[float] = None) -> Dict[str, Any]:
    """Benchmark evidence-based candidate scoring vs static round-robin baseline.

    Explicitly returns `source="simulated"` because outcomes are synthetic.
    """
    current = 1_700_000_000.0 if now is None else float(now)
    candidates = ["alpha", "beta", "gamma"]
    scenarios = [
        {
            "id": "cold-start-tie",
            "category": "backend",
            "outcomes": [],
            "entries": [],
            "expected": "alpha",
            "note": "Cold start preserves caller order without hard-coded vendor preference",
        },
        {
            "id": "category-specialist-backend",
            "category": "backend",
            "outcomes": [
                {"ts": current - 3600, "agent": "alpha", "category": "backend", "status": "done", "approved_first_try": False, "revisions": 2},
                {"ts": current - 3500, "agent": "alpha", "category": "backend", "status": "failed", "approved_first_try": False, "revisions": 2, "workflow_regressions": 1},
                {"ts": current - 3400, "agent": "beta", "category": "backend", "status": "done", "approved_first_try": True, "revisions": 0},
                {"ts": current - 3300, "agent": "beta", "category": "backend", "status": "done", "approved_first_try": True, "revisions": 0},
                {"ts": current - 3200, "agent": "beta", "category": "backend", "status": "done", "approved_first_try": True, "revisions": 0},
            ],
            "entries": [],
            "expected": "beta",
            "note": "Strong verified backend track record beats failing peer",
        },
        {
            "id": "sample-size-confidence",
            "category": "tests",
            "outcomes": [
                {"ts": current - 2000, "agent": "gamma", "category": "tests", "status": "done", "approved_first_try": True, "revisions": 0},
            ] + [
                {"ts": current - 1000 - i * 10, "agent": "beta", "category": "tests", "status": "done", "approved_first_try": i < 9, "revisions": 0 if i < 9 else 1}
                for i in range(10)
            ],
            "entries": [],
            "expected": "beta",
            "note": "Bayesian smoothing ranks 9/10 higher than 1/1 single sample",
        },
        {
            "id": "recency-recovery-over-stale-failure",
            "category": "frontend",
            "outcomes": [
                {"ts": current - 120 * 86400, "agent": "alpha", "category": "frontend", "status": "failed", "approved_first_try": False, "revisions": 2, "workflow_regressions": 1},
                {"ts": current - 119 * 86400, "agent": "alpha", "category": "frontend", "status": "failed", "approved_first_try": False, "revisions": 2},
                {"ts": current - 3600, "agent": "alpha", "category": "frontend", "status": "done", "approved_first_try": True, "revisions": 0},
                {"ts": current - 3500, "agent": "alpha", "category": "frontend", "status": "done", "approved_first_try": True, "revisions": 0},
                {"ts": current - 3400, "agent": "alpha", "category": "frontend", "status": "done", "approved_first_try": True, "revisions": 0},
                {"ts": current - 3300, "agent": "beta", "category": "frontend", "status": "done", "approved_first_try": False, "revisions": 1},
                {"ts": current - 3200, "agent": "beta", "category": "frontend", "status": "done", "approved_first_try": False, "revisions": 1},
            ],
            "entries": [],
            "expected": "alpha",
            "note": "Recent clean outcomes recover ahead of 120-day-old failures",
        },
        {
            "id": "timeout-and-regression-demotion",
            "category": "devops",
            "outcomes": [
                {"ts": current - 2000, "agent": "alpha", "category": "devops", "status": "done", "approved_first_try": True, "revisions": 0, "workflow_regressions": 2},
                {"ts": current - 1900, "agent": "alpha", "category": "devops", "status": "done", "approved_first_try": True, "revisions": 0, "workflow_regressions": 1},
                {"ts": current - 1800, "agent": "beta", "category": "devops", "status": "done", "approved_first_try": True, "revisions": 0, "workflow_regressions": 0},
                {"ts": current - 1700, "agent": "beta", "category": "devops", "status": "done", "approved_first_try": True, "revisions": 0, "workflow_regressions": 0},
            ],
            "entries": [
                {"ts": current - 600, "agent": "alpha", "ok": False, "timed_out": True},
                {"ts": current - 500, "agent": "alpha", "ok": False, "timed_out": True},
                {"ts": current - 400, "agent": "beta", "ok": True, "timed_out": False},
                {"ts": current - 300, "agent": "beta", "ok": True, "timed_out": False},
            ],
            "expected": "beta",
            "note": "Workflow regressions and recent timeouts reliably demote unstable worker",
        },
    ]

    details = []
    evidence_hits = 0
    baseline_hits = 0
    for idx, sc in enumerate(scenarios):
        ranked = ledger.score_candidates(
            candidates,
            category=sc["category"],
            outcomes=sc["outcomes"],
            ledger_entries=sc["entries"],
            now=current,
        )
        picked = ranked[0]["agent"]
        baseline_pick = candidates[idx % len(candidates)]
        ev_ok = picked == sc["expected"]
        base_ok = baseline_pick == sc["expected"]
        evidence_hits += int(ev_ok)
        baseline_hits += int(base_ok)
        details.append({
            "id": sc["id"],
            "category": sc["category"],
            "expected": sc["expected"],
            "evidence_pick": picked,
            "baseline_pick": baseline_pick,
            "evidence_passed": ev_ok,
            "baseline_passed": base_ok,
            "top_score": ranked[0]["score"],
            "note": sc["note"],
        })

    n = len(scenarios)
    return {
        "schema_version": 1,
        "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
        "kind": "routing_simulation",
        "source": "simulated",
        "total_scenarios": n,
        "evidence_passed": evidence_hits,
        "baseline_passed": baseline_hits,
        "routing_accuracy": round(evidence_hits / n, 4),
        "baseline_accuracy": round(baseline_hits / n, 4),
        "accuracy_delta": round((evidence_hits - baseline_hits) / n, 4),
        "scenarios": details,
    }


def save_eval_report(report: Dict[str, Any]) -> Path:
    """Persist machine-readable evaluation report under OMNICLI_HOME/evals/ with 0o600."""
    eval_root = paths.evals_dir()
    security.ensure_private_dir(eval_root, mode=0o700)
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    out_path = eval_root / f"eval-{stamp}.json"
    clean = security.redact_structure(report)
    json.dumps(clean, allow_nan=False)
    security.atomic_write_json(out_path, clean, mode=0o600, private_parent=True, reject_symlinks=True)
    return out_path


def list_eval_reports(limit: int = 10) -> List[Dict[str, Any]]:
    """Read recent stored evaluation report summaries, newest first."""
    limit_val = int(limit)
    if limit_val <= 0:
        return []
    eval_root = paths.evals_dir()
    if not eval_root.is_dir() or eval_root.is_symlink():
        return []
    files = sorted(
        (p for p in eval_root.iterdir() if p.is_file() and not p.is_symlink() and p.suffix == ".json"),
        key=lambda p: p.name,
        reverse=True,
    )
    out: List[Dict[str, Any]] = []
    for fpath in files:
        if len(out) >= limit_val:
            break
        try:
            text, trunc, _s = security.safe_read_text(fpath, max_bytes=2_000_000, reject_symlinks=True)
            if trunc:
                continue
            data = json.loads(text, parse_constant=_reject_non_finite_json)
            if isinstance(data, dict):
                data["_file"] = fpath.name
                out.append(data)
        except Exception:
            continue
    return out


def run_eval_suite(
    agent_ids: Optional[Sequence[str]] = None,
    *,
    category: Optional[str] = None,
    suite_path: Optional[Path] = None,
    fake_script: Optional[Path] = None,
    runner: Optional[Callable[..., agents.AgentRun]] = None,
    save: bool = True,
) -> Dict[str, Any]:
    """Run built-in or custom eval suite for installed agents or a fake-agent binary."""
    agent_list = list(agent_ids) if agent_ids is not None else None
    if agent_list is not None and not agent_list:
        raise ValueError("agent_ids must not be empty when specified")
    cases = load_eval_suite(path=suite_path, category=category)
    specs = agents.load_agent_specs()
    evaluations: List[Dict[str, Any]] = []
    source = "fake" if fake_script is not None else "provider"

    if fake_script is not None:
        if not str(fake_script).strip():
            raise ValueError("fake-agent script path must not be empty")
        raw_script = Path(fake_script).expanduser()
        if raw_script.is_symlink() or security.has_symlink_component(raw_script):
            raise ValueError(f"refusing symlinked fake-agent script: {raw_script}")
        script_path = raw_script.resolve()
        if not script_path.is_file():
            raise ValueError(f"fake-agent script does not exist: {script_path}")
        if not os.access(script_path, os.X_OK):
            raise ValueError(f"fake-agent script is not executable: {script_path}")
        target_ids = agent_list if agent_list is not None else ["fake-agent"]
        for aid in target_ids:
            spec = {
                "id": aid,
                "name": aid,
                "bin": str(script_path),
                "readonly": ["eval", "{prompt}"],
                "edit": ["eval", "{prompt}"],
                "_isolate_env": True,
            }
            evaluations.append(evaluate_agent(aid, spec, cases, source="fake", runner=runner))
    else:
        targets = agent_list if agent_list is not None else list(specs.keys())
        for aid in targets:
            if aid not in specs:
                raise ValueError(f"unknown agent {aid!r}; known adapters: {', '.join(specs)}")
            spec = specs[aid]
            if not runner and (not agents.resolve_bin(spec) or not spec.get("readonly")):
                continue
            evaluations.append(evaluate_agent(aid, spec, cases, source=source, runner=runner))

    report: Dict[str, Any] = {
        "schema_version": 1,
        "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
        "source": source,
        "suite": str(suite_path) if suite_path else "builtin",
        "category": category or "all",
        "case_count": len(cases),
        "evaluations": evaluations,
    }
    if save and evaluations:
        saved = save_eval_report(report)
        report["report_path"] = str(saved)
    return report
