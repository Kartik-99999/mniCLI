"""Snapshot construction, log scanning, and run discovery for `omnicli status`."""

from __future__ import annotations

import math
import os
import re
import shlex
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from omnicli import runs
from omnicli.paths import project_state_dir

TAIL_LINES = 3
COUNT_KEYS = ("done", "failed", "running", "pending", "skipped")

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def _q(path) -> str:
    return shlex.quote(str(path))


def _int(v, default: int = 0) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _float(v) -> Optional[float]:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _clean(text: str) -> str:
    """Strip ANSI escapes / control chars so agent output can't garble the terminal."""
    text = _ANSI_RE.sub("", str(text)).replace("\t", "    ")
    return _CTRL_RE.sub("", text)


def fmt_duration(seconds) -> str:
    """Format elapsed seconds compactly (`5s`, `1m 05s`, `1h 02m`, `1d 1h`)."""
    s = max(0, int(seconds or 0))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m {s % 60:02d}s"
    if s < 86400:
        return f"{s // 3600}h {(s % 3600) // 60:02d}m"
    return f"{s // 86400}d {(s % 86400) // 3600}h"


def fmt_ago(ts, now: float) -> str:
    """Format timestamp relative to `now`."""
    t = _float(ts)
    if not t:
        return "unknown"
    delta = now - t
    if delta < 5:
        return "just now"
    return fmt_duration(delta) + " ago"


def _has_state(d: Path) -> bool:
    return (project_state_dir(d) / "state.json").is_file()


def resolve_run(ref: Optional[str] = None, dir_opt: Optional[str] = None,
                cwd: Optional[str] = None) -> Tuple[Optional[Path], str]:
    """(project dir, "") or (None, friendly error). Order: -d DIR, REF, current dir, most recent run."""
    if dir_opt:
        d = Path(dir_opt).expanduser().resolve()
        if not d.is_dir():
            return None, f"Directory {d} does not exist.\n  List known runs with: omnicli runs"
        if _has_state(d):
            return d, ""
        return None, (f"No team run in {d} (no .omnicli/team/state.json).\n"
                      f"  Start one there: omnicli team \"<goal>\" -d {_q(d)}\n"
                      f"  Or list runs:    omnicli runs")
    if ref:
        rec = runs.find_run(ref)
        if rec and rec.get("dir"):
            return Path(rec["dir"]), ""
        return None, f"No team run matches '{ref}'.\n  List runs with: omnicli runs"
    try:
        here = Path(cwd).expanduser().resolve() if cwd else Path.cwd()
    except OSError:
        here = None
    if here is not None and _has_state(here):
        return here, ""
    rec = runs.most_recent_run()
    if rec and rec.get("dir"):
        return Path(rec["dir"]), ""
    return None, ("No team runs found yet.\n"
                  "  Start one:  omnicli team \"<goal>\" -d DIR\n"
                  "  List runs:  omnicli runs")


def find_task_log(logs_dir: Path, task_id: str, known_agents=None) -> Optional[Dict]:
    """Newest attempt log of a task: {agent, n, started, md, stderr} or None."""
    try:
        entries = list(Path(logs_dir).iterdir())
    except OSError:
        return None
    pat = re.compile(r"^" + re.escape(task_id) + r"-(?P<agent>.+)-(?P<n>\d+)(?P<ext>\.prompt\.md|\.stderr\.log|\.md)$")
    groups: Dict[Tuple[str, int], Dict] = {}
    for p in entries:
        m = pat.match(p.name)
        if not m:
            continue
        agent = m.group("agent")
        if known_agents and agent not in known_agents:
            continue
        try:
            mtime = p.stat().st_mtime
        except OSError:
            continue
        g = groups.setdefault((agent, int(m.group("n"))), {"agent": agent, "n": int(m.group("n")),
                                                          "started": None, "first_seen": mtime,
                                                          "md": None, "stderr": None})
        g["first_seen"] = min(g["first_seen"], mtime)
        ext = m.group("ext")
        if ext == ".prompt.md":
            g["started"] = mtime
        elif ext == ".md":
            g["md"] = p
        else:
            g["stderr"] = p
    if not groups:
        return None
    for g in groups.values():
        if g["started"] is None:
            g["started"] = g["first_seen"]
        del g["first_seen"]
    return max(groups.values(), key=lambda g: (g["started"], g["n"]))


def find_latest_agent_log(logs_dir: Path, agent: str, task_ids=None) -> Optional[Path]:
    """Newest worker output log for an agent, including completed tasks."""
    try:
        entries = list(Path(logs_dir).iterdir())
    except OSError:
        return None
    pat = re.compile(r"^(?P<task>.+)-" + re.escape(agent) + r"-\d+\.md$")
    allowed = set(str(tid) for tid in task_ids or [])
    candidates = []
    for path in entries:
        match = pat.match(path.name)
        if not match:
            continue
        task_id = match.group("task")
        if task_ids is not None and task_id not in allowed:
            continue
        try:
            candidates.append((path.stat().st_mtime, path))
        except OSError:
            continue
    return max(candidates, key=lambda item: item[0])[1] if candidates else None


def find_active_review(logs_dir: Path, tasks: List[Dict], alive: bool, known_agents=None) -> Optional[Dict]:
    """Find the newest lead-review prompt for a still-running task, if any."""
    if not alive:
        return None
    try:
        entries = list(Path(logs_dir).iterdir())
    except OSError:
        return None
    pattern = re.compile(r"^lead-\d+-review-(?P<agent>.+)\.prompt\.md$")
    by_id = {str(t.get("id") or "?"): t for t in tasks if isinstance(t, dict)}
    candidates = []
    for prompt in entries:
        match = pattern.match(prompt.name)
        if not match or prompt.is_symlink():
            continue
        try:
            started = prompt.stat().st_mtime
            from omnicli import security
            contents, _tr, _sz = security.safe_read_text(prompt, root=logs_dir, max_bytes=500_000, reject_symlinks=True)
        except (OSError, security.SecurityError):
            continue
        task_match = re.search(r"^TASK\s+([^\s:]+):", contents, re.M)
        if not task_match:
            continue
        task_id = task_match.group(1)
        task = by_id.get(task_id)
        if not task or task.get("status") != "running":
            continue
        worker_log = find_task_log(Path(logs_dir), task_id, known_agents)
        if worker_log and worker_log.get("started") and worker_log["started"] > started:
            continue
        output = prompt.with_name(prompt.name[:-len(".prompt.md")] + ".md")
        candidates.append((started, {"agent": match.group("agent"), "task_id": task_id,
                                     "task_title": str(task.get("title") or task_id),
                                     "builder": str(task.get("agent_used") or task.get("assignee") or ""),
                                     "output": output}))
    return max(candidates, key=lambda item: item[0])[1] if candidates else None


def _task_blockers(task: Dict, statuses: Dict[str, str], interrupted: bool) -> List[str]:
    status = str(task.get("status") or "pending")
    note = str(task.get("review_note") or "").strip()
    if status == "failed":
        if not note:
            attempts = task.get("attempts") if isinstance(task.get("attempts"), list) else []
            last = attempts[-1] if attempts and isinstance(attempts[-1], dict) else {}
            result = str(last.get("result") or "")
            note = result if result and result != "approved" else "Task failed; inspect its logs"
        return [note]
    if status == "skipped":
        return [note or "Task was skipped"]
    if status == "running" and interrupted:
        return ["Run was interrupted while this task was running"]
    if status == "pending":
        deps = task.get("depends_on") if isinstance(task.get("depends_on"), list) else []
        waiting = [str(dep) for dep in deps if statuses.get(str(dep)) != "done"]
        if waiting:
            return ["Waiting for " + ", ".join(waiting)]
    return []


def tail_lines(path: Optional[Path], count: int = TAIL_LINES, max_bytes: int = 16384) -> List[str]:
    """Last `count` non-empty lines of a (possibly huge) text file, cleaned of escape codes."""
    if not path or os.path.islink(str(path)):
        return []
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(path), flags)
        with os.fdopen(fd, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - max_bytes))
            data = fh.read()
    except OSError:
        return []
    lines = [_clean(l).rstrip() for l in data.decode("utf-8", errors="replace").splitlines()]
    return [l for l in lines if l.strip()][-count:]


def build_snapshot(project_dir, state: Dict, now: Optional[float] = None) -> Dict:
    """Everything `status` shows, as a dict. Keys starting with '_' are display-only (not in --json)."""
    now = time.time() if now is None else now
    d = Path(project_dir).expanduser().resolve()
    sdir = project_state_dir(d)
    logs_dir = sdir / "logs"

    phase = str(state.get("phase") or "unknown")
    pid = _int(state.get("pid"))
    alive = phase in ("planning", "running") and runs.pid_alive(pid)
    interrupted = phase in ("planning", "running") and not alive
    lead = str(state.get("lead") or "")
    workers = [str(w) for w in state.get("workers") or []] if isinstance(state.get("workers"), list) else []

    raw_tasks = [t for t in (state.get("tasks") or []) if isinstance(t, dict)] \
        if isinstance(state.get("tasks"), list) else []
    task_statuses = {str(t.get("id") or "?"): str(t.get("status") or "pending") for t in raw_tasks}
    raw_by_id = {str(t.get("id") or "?"): t for t in raw_tasks}
    known = set(workers) | ({lead} if lead else set())
    for t in raw_tasks:
        known.update(str(x) for x in (t.get("assignee"), t.get("agent_used")) if x)
        for a in t.get("attempts") or []:
            if isinstance(a, dict) and a.get("agent"):
                known.add(str(a["agent"]))

    counts = {k: 0 for k in COUNT_KEYS}
    tasks: List[Dict] = []
    live: Dict[str, Dict] = {}
    for t in raw_tasks:
        tid = str(t.get("id") or "?")
        status = str(t.get("status") or "pending")
        if status in counts:
            counts[status] += 1
        attempts = t.get("attempts") if isinstance(t.get("attempts"), list) else []
        worker = str(t.get("agent_used") or t.get("assignee") or "")
        duration = _float(t.get("duration_sec")) or 0.0
        if status == "running":
            log = find_task_log(logs_dir, tid, known)
            info = {"agent": worker, "attempt": len(attempts) + 1, "elapsed": None, "lines": [], "source": ""}
            if log:
                worker = log["agent"]
                info["agent"] = log["agent"]
                info["attempt"] = log["n"]
                if alive and log["started"]:
                    duration = max(0.0, now - log["started"])
                    info["elapsed"] = duration
                lines = tail_lines(log["md"])
                source = "output"
                if not lines:
                    lines = tail_lines(log["stderr"])
                    source = "stderr" if lines else ""
                info["lines"], info["source"] = lines, source
            live[tid] = info
        tasks.append({
            "id": tid,
            "title": str(t.get("title") or tid),
            "worker": worker,
            "status": status,
            "tries": len(attempts),
            "duration_sec": round(duration, 1),
            "commit": str(t.get("commit") or ""),
        })
    counts["total"] = len(tasks)
    active_review = find_active_review(logs_dir, raw_tasks, alive, known)

    agent_order = list(dict.fromkeys(([lead] if lead else []) + workers + sorted(known)))
    agents: List[Dict] = []
    for agent in agent_order:
        assigned = [t for t in tasks if t["worker"] == agent]
        current = [t for t in assigned if t["status"] == "running"]
        done = [t for t in assigned if t["status"] == "done"]
        progress = {key: sum(1 for t in assigned if t["status"] == key)
                    for key in ("done", "running", "pending", "failed", "skipped")}
        progress["total"] = len(assigned)
        blockers = [{"task_id": t["id"], "reason": reason}
                    for t in assigned
                    for reason in _task_blockers(raw_by_id.get(t["id"], {}), task_statuses, interrupted)]

        latest_output = ""
        reviewing_task = None
        if active_review and active_review["agent"] == agent:
            reviewing_task = {key: active_review[key] for key in ("task_id", "task_title", "builder")}
            output_lines = tail_lines(active_review["output"], 1)
            latest_output = output_lines[-1] if output_lines else "Reviewing the worker's changes"
        elif current:
            live_info = live.get(current[-1]["id"], {})
            lines = live_info.get("lines") or []
            if lines:
                latest_output = lines[-1]
            elif agent == "human":
                latest_output = "Waiting for your input in the run terminal"
        if not latest_output:
            allowed_log_tasks = []
            for raw in raw_tasks:
                tid = str(raw.get("id") or "?")
                attempts = raw.get("attempts") if isinstance(raw.get("attempts"), list) else []
                ran_as_agent = any(isinstance(a, dict) and str(a.get("agent") or "") == agent for a in attempts)
                if ran_as_agent or (raw.get("status") == "running" and
                                    any(t["id"] == tid for t in assigned)):
                    allowed_log_tasks.append(tid)
            latest_log = find_latest_agent_log(logs_dir, agent, allowed_log_tasks)
            output_lines = tail_lines(latest_log, 1)
            latest_output = output_lines[-1] if output_lines else ""

        if current:
            agent_status = "working" if alive else "interrupted"
        elif reviewing_task:
            agent_status = "reviewing"
        elif agent == lead and alive and phase == "planning":
            agent_status = "planning"
        elif agent == lead and alive and sum(counts.values()) and not counts.get("running") \
                and not counts.get("pending"):
            agent_status = "checking"
        elif blockers:
            agent_status = "blocked"
        elif progress["pending"]:
            agent_status = "queued"
        elif done:
            agent_status = "done"
        else:
            agent_status = "idle"

        agents.append({
            "id": agent,
            "role": "lead" if agent == lead else "worker",
            "status": agent_status,
            "progress": progress,
            "current_tasks": [{"id": t["id"], "title": t["title"]} for t in current],
            "latest_output": latest_output,
            "reviewing_task": reviewing_task,
            "blockers": blockers,
            "completed_work": [{"id": t["id"], "title": t["title"],
                                "summary": str(raw_by_id.get(t["id"], {}).get("summary") or "")}
                               for t in done],
        })

    final = state.get("final") if isinstance(state.get("final"), dict) and state.get("final") else None
    report = sdir / "REPORT.md"
    return {
        "dir": str(d),
        "project_name": str(state.get("project_name") or ""),
        "goal": str(state.get("goal") or ""),
        "phase": phase,
        "alive": alive,
        "interrupted": interrupted,
        "pid": pid,
        "lead": lead,
        "workers": workers,
        "round": _int(state.get("round"), 1),
        "started_at": _float(state.get("started_at")),
        "updated_at": _float(state.get("updated_at")),
        "counts": counts,
        "tasks": tasks,
        "agents": agents,
        "final": final,
        "report": str(report) if report.is_file() else None,
        "_live": live,
        "_logs": str(logs_dir),
    }


def to_json(snap: Dict) -> Dict:
    """Return a JSON-safe snapshot omitting `_` display-only fields."""
    return {k: v for k, v in snap.items() if not k.startswith("_")}
