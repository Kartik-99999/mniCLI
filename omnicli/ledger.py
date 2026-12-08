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
from pathlib import Path
import re
import threading
import time
from typing import Dict, Iterable, List, Optional

from omnicli import security, storage
from omnicli.paths import ledger_path, quota_resets_path, skill_outcomes_path, team_memory_path

_lock = threading.Lock()

SKILL_CATEGORIES = ("frontend", "backend", "tests", "docs", "devops", "design", "other")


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
        if not line:
            continue
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if not isinstance(e, dict):
            continue
        try:
            ts = float(e.get("ts", 0) or 0)
        except (TypeError, ValueError):
            ts = 0.0
        if ts < since:
            continue
        if agent and e.get("agent") != agent:
            continue
        if run_dir and e.get("run_dir") != run_dir:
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
        try:
            g["seconds"] += float(e.get("duration_sec", 0) or 0)
        except (TypeError, ValueError):
            pass
        try:
            g["est_tokens_in"] += int(e.get("est_tokens_in", 0) or 0)
        except (TypeError, ValueError):
            pass
        try:
            g["est_tokens_out"] += int(e.get("est_tokens_out", 0) or 0)
        except (TypeError, ValueError):
            pass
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
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if not isinstance(item, dict) or not item.get("agent"):
            continue
        try:
            rnd = int(item.get("round", 1) or 1)
        except (TypeError, ValueError):
            rnd = 1
        key = (str(item.get("run_dir", "") or ""), str(item.get("task_id", "") or ""), rnd)
        try:
            item_ts = float(item.get("ts", 0) or 0)
        except (TypeError, ValueError):
            item_ts = 0.0
        try:
            prev_ts = float(latest[key].get("ts", 0) or 0) if key in latest else -1.0
        except (TypeError, ValueError):
            prev_ts = 0.0
        if key not in latest or item_ts >= prev_ts:
            latest[key] = item
    return list(latest.values())


def skill_rankings(min_tasks: int = 1) -> List[Dict]:
    """Local per-category agent outcomes, best first within each category."""
    groups = {}
    for item in task_outcomes():
        category = str(item.get("category", "other") or "other")
        agent = str(item.get("agent", "") or "")
        if category not in SKILL_CATEGORIES or not agent:
            continue
        group = groups.setdefault((category, agent), {"category": category, "agent": agent, "tasks": 0,
                                                       "first_try": 0, "revisions": 0, "seconds": 0.0})
        group["tasks"] += 1
        group["first_try"] += int(bool(item.get("approved_first_try")))
        try:
            group["revisions"] += int(item.get("revisions", 0) or 0)
        except (TypeError, ValueError):
            pass
        try:
            group["seconds"] += float(item.get("duration_sec", 0) or 0)
        except (TypeError, ValueError):
            pass
    rows = []
    for row in groups.values():
        if row["tasks"] < min_tasks:
            continue
        count = row["tasks"]
        row["first_try_rate"] = round(row["first_try"] / count, 3)
        row["avg_revisions"] = round(row["revisions"] / count, 2)
        row["avg_seconds"] = round(row["seconds"] / count, 1)
        rows.append(row)
    rows.sort(key=lambda row: (row["category"], -row["first_try_rate"], row["avg_revisions"], row["avg_seconds"], row["agent"]))
    return rows


def skill_recommendations(min_tasks: int = 3) -> Dict[str, Dict]:
    """Best measured agent per category; sparse history is not used for routing."""
    recommendations = {}
    for row in skill_rankings(min_tasks=min_tasks):
        recommendations.setdefault(row["category"], row)
    return recommendations


def record_quota_reset(agent: str, reset_at: float, reason: str = "") -> None:
    """Remember the most recent plan-cap reset notice for one agent (locked & redacted)."""
    try:
        path = quota_resets_path()

        def _update(current: Dict) -> None:
            old = current.get(agent) if isinstance(current.get(agent), dict) else {}
            try:
                old_at = float(old.get("reset_at", 0) or 0)
            except (TypeError, ValueError):
                old_at = 0.0
            if float(reset_at) >= old_at:
                clean_reason = security.redact_secrets(str(reason or ""), redact_paths=True)[:240]
                current[agent] = {
                    "reset_at": float(reset_at),
                    "reason": clean_reason,
                    "observed_at": time.time(),
                }

        storage.update_json_locked(path, _update, sort_keys=True)
    except Exception:
        pass


def active_quota_resets(now: Optional[float] = None) -> Dict[str, Dict]:
    data, _warn = storage.read_json_object(quota_resets_path(), quarantine_corrupt=True)
    current = time.time() if now is None else float(now)
    active: Dict[str, Dict] = {}
    for agent, item in data.items():
        if not isinstance(item, dict):
            continue
        try:
            reset_at = float(item.get("reset_at", 0) or 0)
        except (TypeError, ValueError):
            continue
        if reset_at > current:
            active[agent] = item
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
