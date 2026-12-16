"""
Usage ledger: one JSON line per AI agent call, appended to ~/.omnicli/ledger.jsonl.

Powers `omnicli usage`. AI CLIs don't report token counts in a common way, so the
ledger stores exact character counts plus *estimated* tokens (chars / 4); anything
that shows token numbers must label them as estimates.

Entry fields (all written by agents.run_agent):
  ts            float  epoch seconds when the call finished
  agent         str    adapter id (claude, codex, agy, muse, ...)
  mode          str    "readonly" (lead) or "edit" (worker)
  kind          str    "plan" | "review" | "final" | "task" | "ping" | "project-review" | "other"
  run_dir       str    project directory of the team run ("" for pings)
  task_id       str    task id for kind=="task" ("" otherwise)
  duration_sec  float
  exit_code     int
  ok            bool
  timed_out     bool
  prompt_chars  int
  output_chars  int
  est_tokens_in  int   prompt_chars // 4
  est_tokens_out int   output_chars // 4
"""

import json
import math
from pathlib import Path
import time
from typing import Any, Dict, Iterable, List, Optional, Sequence

from omnicli import security, storage
from omnicli.paths import ledger_path, quota_resets_path, skill_outcomes_path, team_memory_path

SKILL_CATEGORIES = ("frontend", "backend", "tests", "docs", "devops", "design", "other")
_OUTCOME_HALF_LIFE_DAYS = 30.0
_LEDGER_HALF_LIFE_DAYS = 14.0
_OUTCOME_DECAY_RATE = math.log(2.0) / (_OUTCOME_HALF_LIFE_DAYS * 86400.0)
_LEDGER_DECAY_RATE = math.log(2.0) / (_LEDGER_HALF_LIFE_DAYS * 86400.0)


def _finite_float(value: Any, default: float = 0.0, minimum: Optional[float] = None) -> float:
    if isinstance(value, bool):
        return default
    try:
        num = float(value if value is not None else default)
    except (TypeError, ValueError, OverflowError):
        return default
    if not math.isfinite(num):
        return default
    if minimum is not None and num < minimum:
        return minimum
    return num


def _finite_int(value: Any, default: int = 0, minimum: Optional[int] = None) -> int:
    if isinstance(value, bool):
        return default
    try:
        if isinstance(value, str):
            raw = float(value.strip())
            if not math.isfinite(raw):
                return default
            num = int(raw)
        elif isinstance(value, float):
            if not math.isfinite(value):
                return default
            num = int(value)
        else:
            num = int(value if value is not None else default)
        if abs(num) > 10**12:
            return default
    except (TypeError, ValueError, OverflowError):
        return default
    if minimum is not None and num < minimum:
        return minimum
    return num


def record(entry: Dict) -> None:
    """Append one entry. Never raises - usage tracking must not break a run."""
    try:
        item = dict(entry)
        item.setdefault("ts", time.time())
        security.append_jsonl_locked(ledger_path(), item, mode=0o600, private_parent=True)
    except Exception:
        pass


def read(since: float = 0.0, agent: Optional[str] = None, run_dir: Optional[str] = None) -> List[Dict]:
    """All entries (oldest first), optionally filtered. Corrupt lines and malformed entries are skipped."""
    path = ledger_path()
    try:
        text, _t, _s = security.safe_read_text(path, max_bytes=20_000_000, reject_symlinks=True, allow_missing=True)
    except Exception:
        return []
    out: List[Dict] = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line[0] != "{":
            continue
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if not isinstance(e, dict):
            continue
        if agent and e.get("agent") != agent:
            continue
        if run_dir and e.get("run_dir") != run_dir:
            continue
        ts = _finite_float(e.get("ts", 0), default=0.0, minimum=0.0)
        if ts < since:
            continue
        out.append(e)
    return out


def make_entry(agent: str, mode: str, meta: Optional[Dict], duration: float, exit_code: int, ok: bool,
               timed_out: bool, prompt: str, output: str) -> Dict:
    meta = meta or {}
    return {
        "ts": time.time(),
        "agent": agent,
        "mode": mode,
        "kind": meta.get("kind", "other"),
        "run_dir": meta.get("run_dir", ""),
        "task_id": meta.get("task_id", ""),
        "duration_sec": round(duration, 2),
        "exit_code": exit_code,
        "ok": ok,
        "timed_out": timed_out,
        "prompt_chars": len(prompt),
        "output_chars": len(output),
        "est_tokens_in": len(prompt) // 4,
        "est_tokens_out": len(output) // 4,
    }


def summarize(entries: Iterable[Dict], key: str = "agent") -> Dict[str, Dict]:
    """Group entries by `key` -> {calls, ok, failed, seconds, est_tokens_in, est_tokens_out}."""
    groups: Dict[str, Dict] = {}
    for e in entries:
        if not isinstance(e, dict):
            continue
        g = groups.setdefault(str(e.get(key, "")), {"calls": 0, "ok": 0, "failed": 0, "seconds": 0.0,
                                                    "est_tokens_in": 0, "est_tokens_out": 0})
        g["calls"] += 1
        g["ok" if e.get("ok") else "failed"] += 1
        g["seconds"] += _finite_float(e.get("duration_sec", 0), default=0.0, minimum=0.0)
        g["est_tokens_in"] += _finite_int(e.get("est_tokens_in", 0), default=0, minimum=0)
        g["est_tokens_out"] += _finite_int(e.get("est_tokens_out", 0), default=0, minimum=0)
    return groups


def record_task_outcome(entry: Dict) -> None:
    """Append a compact task result; never persist prompts, diffs, or source content here."""
    try:
        security.append_jsonl_locked(skill_outcomes_path(), dict(entry), mode=0o600, private_parent=True)
    except Exception:
        pass


def task_outcomes() -> List[Dict]:
    path = skill_outcomes_path()
    try:
        text, _t, _s = security.safe_read_text(path, max_bytes=10_000_000, reject_symlinks=True, allow_missing=True)
    except Exception:
        return []
    latest = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line[0] != "{":
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if not isinstance(item, dict) or not item.get("agent"):
            continue
        rnd = _finite_int(item.get("round", 1), default=1)
        key = (str(item.get("run_dir", "") or ""), str(item.get("task_id", "") or ""), rnd)
        item_ts = _finite_float(item.get("ts", 0), default=0.0, minimum=0.0)
        prev_ts = _finite_float(latest[key].get("ts", 0), default=0.0, minimum=0.0) if key in latest else -1.0
        if key not in latest or item_ts >= prev_ts:
            latest[key] = item
    return list(latest.values())


def _decay_weight_fast(ts: float, now: float, decay_rate: float) -> float:
    if ts <= 0 or now <= ts or decay_rate <= 0:
        return 1.0
    weight = math.exp(-decay_rate * (now - ts))
    if not math.isfinite(weight):
        return 0.05
    return 0.05 if weight < 0.05 else (1.0 if weight > 1.0 else weight)


def _decay_weight(ts: float, now: float, half_life_days: float) -> float:
    """Exponential time decay clamped to [0.05, 1.0] so recent evidence outweighs stale runs."""
    ts_val = _finite_float(ts, default=0.0, minimum=0.0)
    now_val = _finite_float(now, default=0.0, minimum=0.0)
    if ts_val <= 0 or now_val <= ts_val or half_life_days <= 0:
        return 1.0
    return _decay_weight_fast(ts_val, now_val, math.log(2.0) / (half_life_days * 86400.0))


def _regression_count(item: Dict) -> int:
    raw = item.get("workflow_regressions", 0)
    if isinstance(raw, (list, tuple, set)):
        return len(raw)
    return _finite_int(raw, default=0, minimum=0)


def _all_agent_reliabilities(entries: Iterable[Dict], current: float,
                             agent_filter: Optional[Sequence[str]] = None) -> Dict[str, Dict]:
    """Compute recency-weighted CLI reliability for all relevant agents in a single pass."""
    allowed = set(agent_filter) if agent_filter is not None else None
    acc: Dict[str, List[float]] = {}
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("kind") == "eval_fake":
            continue
        agent = entry.get("agent")
        if not isinstance(agent, str) or not agent or (allowed is not None and agent not in allowed):
            continue
        bucket = acc.get(agent)
        if bucket is None:
            bucket = [0, 0, 0, 0.0, 0.0, 0.0]
            acc[agent] = bucket
        ts = _finite_float(entry.get("ts", 0), default=0.0, minimum=0.0)
        w = _decay_weight_fast(ts, current, _LEDGER_DECAY_RATE)
        bucket[0] += 1
        bucket[3] += w
        if entry.get("ok"):
            bucket[1] += 1
            bucket[4] += w
        if entry.get("timed_out"):
            bucket[2] += 1
            bucket[5] += w

    out: Dict[str, Dict] = {}
    for agent, b in acc.items():
        w_calls = b[3]
        if w_calls <= 0:
            continue
        calls = int(b[0])
        ok_calls = int(b[1])
        timed_out_calls = int(b[2])
        bayes_ok = (b[4] + 2.5) / (w_calls + 2.5)
        timeout_penalty = max(0.4, 1.0 - 0.35 * (b[5] / w_calls))
        score = bayes_ok * timeout_penalty
        if not math.isfinite(score):
            score = 1.0
        out[agent] = {
            "agent": agent,
            "calls": calls,
            "ok_calls": ok_calls,
            "timed_out": timed_out_calls,
            "ok_rate": round(ok_calls / calls, 3),
            "timeout_rate": round(timed_out_calls / calls, 3),
            "reliability_score": round(max(0.1, min(1.0, score)), 4),
        }
    return out


def agent_reliability(agent: str, entries: Optional[Iterable[Dict]] = None,
                      now: Optional[float] = None) -> Dict:
    """Recency-weighted CLI reliability and timeout penalty derived from ledger calls."""
    current = _finite_float(time.time() if now is None else now, default=time.time(), minimum=0.0)
    rows = read(agent=agent) if entries is None else entries
    summary = _all_agent_reliabilities(rows, current, agent_filter=(agent,))
    if agent in summary:
        return summary[agent]
    return {"agent": agent, "calls": 0, "ok_calls": 0, "timed_out": 0,
            "ok_rate": 1.0, "timeout_rate": 0.0, "reliability_score": 1.0}


def _compute_evidence_score(w_tasks: float, w_first_try: float, w_done: float,
                            w_revisions: float, w_regressions: float,
                            reliability: float) -> float:
    """Compute evidence-based routing score in [0, 1] with neutral 0.50 cold-start prior."""
    rel = _finite_float(reliability, default=1.0, minimum=0.0)
    if rel > 1.0:
        rel = 1.0
    if w_tasks <= 0 or not math.isfinite(w_tasks):
        return round(max(0.0, min(1.0, 0.50 * rel)), 4)
    bayes_first_pass = (max(0.0, w_first_try) + 1.0) / (w_tasks + 2.0)
    bayes_done = (max(0.0, w_done) + 1.0) / (w_tasks + 2.0)
    avg_rev_w = max(0.0, w_revisions) / max(w_tasks, 1e-9)
    avg_reg_w = max(0.0, w_regressions) / max(w_tasks, 1e-9)
    penalty = 1.0 + 0.25 * avg_rev_w + 0.45 * avg_reg_w
    raw = ((0.70 * bayes_first_pass + 0.30 * bayes_done) / penalty) * rel
    if not math.isfinite(raw):
        return 0.5
    return round(max(0.0, min(1.0, raw)), 4)


def skill_rankings(min_tasks: int = 1, now: Optional[float] = None,
                   outcomes: Optional[Iterable[Dict]] = None,
                   entries: Optional[Iterable[Dict]] = None) -> List[Dict]:
    """Local per-category agent outcomes weighted by recency, regressions, and reliability."""
    current = _finite_float(time.time() if now is None else now, default=time.time(), minimum=0.0)
    outcome_rows = task_outcomes() if outcomes is None else list(outcomes)
    ledger_rows = read() if entries is None else list(entries)
    groups = {}
    for item in outcome_rows:
        if not isinstance(item, dict):
            continue
        category = str(item.get("category", "other") or "other")
        agent = item.get("agent")
        if not isinstance(agent, str) or not agent or category not in SKILL_CATEGORIES:
            continue
        group = groups.setdefault((category, agent), {
            "category": category, "agent": agent, "tasks": 0, "first_try": 0,
            "done_count": 0, "failed_count": 0, "revisions": 0, "regressions": 0,
            "seconds": 0.0, "w_tasks": 0.0, "w_first_try": 0.0, "w_done": 0.0,
            "w_revisions": 0.0, "w_regressions": 0.0,
        })
        ts = _finite_float(item.get("ts", 0), default=0.0, minimum=0.0)
        w = _decay_weight_fast(ts, current, _OUTCOME_DECAY_RATE)
        first_try = int(bool(item.get("approved_first_try")))
        status = str(item.get("status", "") or "").lower()
        done = 1 if (status == "done" or first_try) else 0
        failed = 1 if status == "failed" else 0
        rev = _finite_int(item.get("revisions", 0), default=0, minimum=0)
        reg = _regression_count(item)
        sec = _finite_float(item.get("duration_sec", 0), default=0.0, minimum=0.0)
        group["tasks"] += 1
        group["first_try"] += first_try
        group["done_count"] += done
        group["failed_count"] += failed
        group["revisions"] += rev
        group["regressions"] += reg
        group["seconds"] += sec
        group["w_tasks"] += w
        group["w_first_try"] += w * first_try
        group["w_done"] += w * done
        group["w_revisions"] += w * rev
        group["w_regressions"] += w * reg

    rel_map = _all_agent_reliabilities(ledger_rows, current)
    rows = []
    for group in groups.values():
        if group["tasks"] < min_tasks:
            continue
        agent = group["agent"]
        count = group["tasks"]
        rel = rel_map[agent]["reliability_score"] if agent in rel_map else 1.0
        evidence_score = _compute_evidence_score(
            group["w_tasks"], group["w_first_try"], group["w_done"],
            group["w_revisions"], group["w_regressions"], rel,
        )
        rows.append({
            "category": group["category"],
            "agent": agent,
            "tasks": count,
            "first_try": group["first_try"],
            "done_count": group["done_count"],
            "failed_count": group["failed_count"],
            "revisions": group["revisions"],
            "regressions": group["regressions"],
            "seconds": group["seconds"],
            "first_try_rate": round(group["first_try"] / count, 3),
            "done_rate": round(group["done_count"] / count, 3),
            "avg_revisions": round(group["revisions"] / count, 2),
            "avg_regressions": round(group["regressions"] / count, 2),
            "avg_seconds": round(group["seconds"] / count, 1),
            "reliability_score": rel,
            "evidence_score": evidence_score,
            "confidence": round(1.0 - math.exp(-count / 4.0), 3),
        })
    rows.sort(key=lambda row: (
        row["category"], -row["evidence_score"], -row["first_try_rate"],
        row["avg_revisions"], row["regressions"], row["avg_seconds"], row["agent"],
    ))
    return rows


def skill_recommendations(min_tasks: int = 3) -> Dict[str, Dict]:
    """Best measured agent per category; sparse history is not used for routing."""
    recommendations = {}
    for row in skill_rankings(min_tasks=min_tasks):
        recommendations.setdefault(row["category"], row)
    return recommendations


def score_candidates(candidates: Sequence[str], category: str = "other",
                     outcomes: Optional[Iterable[Dict]] = None,
                     ledger_entries: Optional[Iterable[Dict]] = None,
                     now: Optional[float] = None) -> List[Dict]:
    """Rank candidate worker adapters for `category` from objective historical outcomes.

    Unseen candidates receive a neutral 0.50 prior so cold-start selection preserves
    the caller's candidate order. As category outcomes accrue, candidates with higher
    first-pass rates, completion rates, lower revisions/regressions, and clean CLI
    reliability rise naturally without any hard-coded model rankings.
    """
    current = _finite_float(time.time() if now is None else now, default=time.time(), minimum=0.0)
    cat = category if category in SKILL_CATEGORIES else "other"
    cand_set = set(candidates)
    outcome_rows = task_outcomes() if outcomes is None else outcomes
    ledger_rows = read() if ledger_entries is None else ledger_entries
    by_agent: Dict[str, Dict[str, float]] = {}
    for item in outcome_rows:
        if not isinstance(item, dict):
            continue
        agent = item.get("agent")
        if not isinstance(agent, str) or not agent or agent not in cand_set:
            continue
        item_cat = str(item.get("category", "other") or "other")
        ts = _finite_float(item.get("ts", 0), default=0.0, minimum=0.0)
        w = _decay_weight_fast(ts, current, _OUTCOME_DECAY_RATE)
        first_try = int(bool(item.get("approved_first_try")))
        status = str(item.get("status", "") or "").lower()
        done = 1 if (status == "done" or first_try) else 0
        rev = _finite_int(item.get("revisions", 0), default=0, minimum=0)
        reg = _regression_count(item)
        acc = by_agent.setdefault(agent, {
            "cat_n": 0.0, "cat_w": 0.0, "cat_first": 0.0, "cat_done": 0.0, "cat_rev": 0.0, "cat_reg": 0.0,
            "all_n": 0.0, "all_w": 0.0, "all_first": 0.0, "all_done": 0.0, "all_rev": 0.0, "all_reg": 0.0,
        })
        acc["all_n"] += 1
        acc["all_w"] += w
        acc["all_first"] += w * first_try
        acc["all_done"] += w * done
        acc["all_rev"] += w * rev
        acc["all_reg"] += w * reg
        if item_cat == cat:
            acc["cat_n"] += 1
            acc["cat_w"] += w
            acc["cat_first"] += w * first_try
            acc["cat_done"] += w * done
            acc["cat_rev"] += w * rev
            acc["cat_reg"] += w * reg

    rel_map = _all_agent_reliabilities(ledger_rows, current, agent_filter=candidates)
    scored = []
    for idx, agent in enumerate(candidates):
        rel_score = rel_map[agent]["reliability_score"] if agent in rel_map else 1.0
        acc = by_agent.get(agent)
        if not acc:
            score = _compute_evidence_score(0.0, 0.0, 0.0, 0.0, 0.0, rel_score)
            scored.append({
                "agent": agent, "category": cat, "score": score,
                "category_tasks": 0, "total_tasks": 0,
                "reliability_score": rel_score, "_idx": idx,
            })
            continue
        cross_weight = max(0.0, 0.35 * max(0.0, 1.0 - acc["cat_n"] / 3.0))
        other_w = max(0.0, acc["all_w"] - acc["cat_w"])
        other_first = max(0.0, acc["all_first"] - acc["cat_first"])
        other_done = max(0.0, acc["all_done"] - acc["cat_done"])
        other_rev = max(0.0, acc["all_rev"] - acc["cat_rev"])
        other_reg = max(0.0, acc["all_reg"] - acc["cat_reg"])
        w_tasks = acc["cat_w"] + cross_weight * other_w
        w_first = acc["cat_first"] + cross_weight * other_first
        w_done = acc["cat_done"] + cross_weight * other_done
        w_rev = acc["cat_rev"] + cross_weight * other_rev
        w_reg = acc["cat_reg"] + cross_weight * other_reg
        score = _compute_evidence_score(w_tasks, w_first, w_done, w_rev, w_reg, rel_score)
        scored.append({
            "agent": agent,
            "category": cat,
            "score": score,
            "category_tasks": int(acc["cat_n"]),
            "total_tasks": int(acc["all_n"]),
            "reliability_score": rel_score,
            "_idx": idx,
        })
    scored.sort(key=lambda row: (-row["score"], row["_idx"]))
    for row in scored:
        row.pop("_idx", None)
    return scored


def record_quota_reset(agent: str, reset_at: float, reason: str = "") -> None:
    """Remember the most recent plan-cap reset notice for one agent (locked & redacted)."""
    reset_val = _finite_float(reset_at, default=0.0, minimum=0.0)
    if reset_val <= 0:
        return
    try:
        path = quota_resets_path()

        def _update(current: Dict) -> None:
            old = current.get(agent) if isinstance(current.get(agent), dict) else {}
            old_at = _finite_float(old.get("reset_at", 0), default=0.0, minimum=0.0)
            if reset_val >= old_at:
                clean_reason = security.redact_secrets(str(reason or ""), redact_paths=True)[:240]
                current[agent] = {
                    "reset_at": reset_val,
                    "reason": clean_reason,
                    "observed_at": time.time(),
                }

        storage.update_json_locked(path, _update, sort_keys=True)
    except Exception:
        pass


def active_quota_resets(now: Optional[float] = None) -> Dict[str, Dict]:
    data, _warn = storage.read_json_object(quota_resets_path(), quarantine_corrupt=False)
    current = _finite_float(time.time() if now is None else now, default=time.time(), minimum=0.0)
    active: Dict[str, Dict] = {}
    for agent, item in data.items():
        if not isinstance(item, dict):
            continue
        reset_at = _finite_float(item.get("reset_at", 0), default=0.0, minimum=0.0)
        if reset_at > current:
            clean = dict(item)
            clean["reset_at"] = reset_at
            active[agent] = clean
    return active


def sanitize_lesson(text: str) -> str:
    """Lessons are reused in later prompts: strip file paths, emails, credentials and tokens."""
    return security.redact_secrets(
        str(text or ""),
        redact_paths=True,
        redact_emails=True,
        redact_high_entropy=True,
    )


def _project_key(project) -> str:
    try:
        return str(Path(project).expanduser().resolve()) if project else ""
    except Exception:
        return str(project or "")


def record_team_lesson(lesson: str, category: str = "other", source: str = "", project: str = "") -> None:
    """Store a short reusable lesson (sanitized, tagged with its project) without prompts, diffs or logs."""
    text = " ".join(sanitize_lesson(lesson).split())[:300]
    if not text:
        return
    proj = _project_key(project)
    item = {"ts": time.time(), "category": category if category in SKILL_CATEGORIES else "other",
            "lesson": text, "source": str(source or "")[:80], "project": proj}
    try:
        path = team_memory_path()
        security.ensure_private_dir(path.parent, mode=0o700)
        with security.file_lock(path):
            known = {
                (str(row.get("project") or ""), str(row.get("lesson", "")).lower())
                for row in read_team_memory()
            }
            if (proj, text.lower()) in known:
                return
            security.append_jsonl_locked(path, item, mode=0o600, private_parent=True)
    except Exception:
        pass


def read_team_memory(category: Optional[str] = None, project: Optional[str] = None) -> List[Dict]:
    """All lessons (category-filtered). With `project`, only lessons that may be used there:
    that project's own lessons, or every lesson when the user chose `memory_scope` = global."""
    path = team_memory_path()
    if not path.exists():
        return []
    scope_project = None
    if project is not None:
        try:
            from omnicli import settings
            scope = str(settings.get("memory_scope") or "project").lower()
        except Exception:
            scope = "project"
        if scope != "global":
            scope_project = _project_key(project)
    try:
        text, _t, _s = security.safe_read_text(path, max_bytes=5_000_000, reject_symlinks=True, allow_missing=True)
    except Exception:
        return []
    items = []
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not (isinstance(row, dict) and row.get("lesson")):
            continue
        if category and row.get("category") != category:
            continue
        if scope_project is not None and row.get("project", "") != scope_project:
            continue
        items.append(row)
    return items
