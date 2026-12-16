"""Shared formatting primitives and run-data gathering for `omnicli export`."""

from __future__ import annotations

import datetime
import glob
import json
import re
import shlex
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from omnicli import __version__, ledger, paths, runs, security

FORMATS = ("md", "json", "html")
EXTENSIONS = {"md": "md", "json": "json", "html": "html"}
LOG_LIMIT = 20000          # chars kept per attempt log (head + tail)
GIT_LIMIT = 200            # most git checkpoints listed
TOKEN_NOTE = ("Token counts are estimates (characters / 4) from the OmniCLI usage ledger; "
              "AI CLIs don't report exact usage.")

_MD_HTML_RE = re.compile(r"<(?=[A-Za-z/!])")
_MD_BAD_LINK_RE = re.compile(r"\]\s*(?:\(\s*|\:\s*)(?:javascript|vbscript|data)\s*:", re.IGNORECASE)


class ExportError(Exception):
    """A friendly, user-facing reason the export could not happen."""


def _s(v: Any) -> str:
    """Any state value as display text (None -> '', lists -> one item per line)."""
    if v is None:
        return ""
    if isinstance(v, (list, tuple)):
        return "\n".join(_s(x) for x in v)
    if isinstance(v, dict):
        return json.dumps(v, ensure_ascii=False)
    return str(v)


def _as_list(v: Any) -> List:
    if v is None or v == "":
        return []
    if isinstance(v, (list, tuple)):
        return [x for x in v if x not in (None, "")]
    return [v]


def _num(v: Any, default: float = 0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def fmt_duration(sec: Any) -> str:
    """Format seconds compactly (`0s`, `45s`, `12m05s`, `1h02m05s`)."""
    s = int(round(_num(sec)))
    if s <= 0:
        return "0s"
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h{m:02d}m{s:02d}s"
    if m:
        return f"{m}m{s:02d}s"
    return f"{s}s"


def _iso(epoch: Any) -> str:
    t = _num(epoch)
    if t <= 0:
        return ""
    try:
        return datetime.datetime.fromtimestamp(t).astimezone().isoformat(timespec="seconds")
    except (OverflowError, OSError, ValueError):
        return ""


def _short_time(epoch: Any) -> str:
    t = _num(epoch)
    if t <= 0:
        return "?"
    try:
        return datetime.datetime.fromtimestamp(t).strftime("%Y-%m-%d %H:%M")
    except (OverflowError, OSError, ValueError):
        return "?"


def _k(n: Any) -> str:
    """Compact token number: 950, 12.3k, 1.2M."""
    n = int(_num(n))
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 10_000:
        return f"{n / 1000:.0f}k"
    if n >= 1000:
        return f"{n / 1000:.1f}k"
    return str(n)


def _q(p: Any) -> str:
    return shlex.quote(str(p))


def _slug(text: str) -> str:
    s = re.sub(r"[^A-Za-z0-9]+", "-", text or "").strip("-").lower()
    return s[:60] or "run"


def _md_prose(v: Any) -> str:
    txt = _MD_HTML_RE.sub("&lt;", _s(v))
    return _MD_BAD_LINK_RE.sub("](#blocked-", txt)


def _attempt_label(a: Dict) -> str:
    rev = int(_num(a.get("revision")))
    return "first try" if rev == 0 else f"revision {rev}"


def _followup_title(f: Any) -> str:
    if isinstance(f, dict):
        return _s(f.get("title") or f.get("name") or f.get("instructions") or json.dumps(f, ensure_ascii=False))
    return _s(f)


def resolve_run_dir(ref: Optional[str] = None, dir_opt: Optional[str] = None, cwd: Optional[Path] = None) -> Path:
    """-d DIR, else REF (runs.find_run), else the cwd if it holds a run, else the most recent run."""
    if dir_opt:
        d = Path(dir_opt).expanduser().resolve()
        if not (paths.project_state_dir(d) / "state.json").exists():
            raise ExportError(f"No OmniCLI team run in {d} (no .omnicli/team/state.json).\n"
                              f"  Start one with:  omnicli team \"<goal>\" -d {_q(d)}\n"
                              f"  Or list runs:    omnicli runs")
        return d
    if ref:
        rec = runs.find_run(ref)
        if not rec:
            raise ExportError(f"No team run matches '{ref}'.\n"
                              f"  List runs with:  omnicli runs\n"
                              f"  Or point at one: omnicli export -d <project-dir>")
        return Path(rec["dir"]).expanduser().resolve()
    here = Path(cwd) if cwd is not None else Path.cwd()
    if (paths.project_state_dir(here) / "state.json").exists():
        return here.expanduser().resolve()
    rec = runs.most_recent_run()
    if rec:
        return Path(rec["dir"]).expanduser().resolve()
    raise ExportError("Nothing to export yet: no OmniCLI team runs found.\n"
                      "  Start one with:  omnicli team \"<goal>\" -d <dir>\n"
                      "  Or point at one: omnicli export -d <project-dir>")


def read_attempt_log(logs_dir: Path, task_id: str, agent: str, n: int, limit: int = LOG_LIMIT) -> Dict[str, Any]:
    """The output log of attempt n (1-based) of a task: logs/<task>-<agent>-<n>.md, cut to ~limit chars."""
    name = f"{task_id}-{agent}-{n}.md"
    info: Dict[str, Any] = {"file": name, "path": "", "found": False, "chars": 0, "truncated": False, "text": ""}
    try:
        path = logs_dir / name
        if not path.is_file():
            # attempt may have been reassigned; any agent with the same task + attempt number will do
            pattern = f"{glob.escape(task_id)}-*-{n}.md"
            cands = sorted(p for p in logs_dir.glob(pattern)
                           if not p.name.endswith((".prompt.md", ".stderr.log")))
            if not cands:
                return info
            path = cands[0]
        if not security.is_within(logs_dir, path, reject_symlinks=True):
            return info
        text, _trunc, total = security.safe_read_text(
            path,
            root=logs_dir,
            max_bytes=2_000_000,
            reject_symlinks=True,
        )
    except (OSError, security.SecurityError):
        return info
    text = security.redact_secrets(text, redact_paths=False, redact_emails=False)
    info.update({"file": path.name, "path": str(path), "found": True, "chars": total})
    if total > limit:
        head = limit // 2
        tail = limit - head
        omitted = total - limit
        text = (text[:head]
                + f"\n\n[... {omitted:,} characters omitted by omnicli export (log was {total:,} chars) - "
                  f"full log: {path} ...]\n\n"
                + text[-tail:])
        info["truncated"] = True
    info["text"] = text
    return info


def gather_usage(run_dir: str, since: float = 0.0) -> Dict[str, Any]:
    """Per-agent / per-kind AI call totals for this run from the usage ledger (tokens are estimates)."""
    entries = ledger.read(since=since, run_dir=run_dir)
    by_agent = ledger.summarize(entries, "agent")
    by_kind = ledger.summarize(entries, "kind")
    totals = {"calls": 0, "ok": 0, "failed": 0, "seconds": 0.0, "est_tokens_in": 0, "est_tokens_out": 0}
    for g in by_agent.values():
        for key in totals:
            totals[key] += g.get(key, 0)
    for groups in (by_agent, by_kind):
        for g in groups.values():
            g["seconds"] = round(g["seconds"], 1)
    totals["seconds"] = round(totals["seconds"], 1)
    return {"estimated": True, "note": TOKEN_NOTE, "by_agent": by_agent, "by_kind": by_kind, "totals": totals}


def gather_git(project_dir: Path, task_ids: Optional[List[str]] = None, limit: int = GIT_LIMIT) -> Dict[str, Any]:
    """Git checkpoints touching the project dir (newest first), if it is a git work tree."""
    info: Dict[str, Any] = {"available": bool(shutil.which("git")), "repo": False, "commits": [],
                            "truncated": False, "limit": limit}
    if not info["available"]:
        return info

    def git(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            security.safe_git_argv(*args),
            cwd=str(project_dir),
            env=security.safe_git_env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            stdin=subprocess.DEVNULL,
        )

    try:
        r = git("rev-parse", "--is-inside-work-tree")
        if r.returncode != 0 or r.stdout.strip() != "true":
            return info
        info["repo"] = True
        r = git("log", f"-n{limit + 1}", "--format=%h%x09%s%x09%an%x09%ad", "--date=iso", "--", ".")
    except (OSError, subprocess.SubprocessError):
        return info
    if r.returncode != 0:        # e.g. a fresh repo with no commits yet
        return info
    lines = [ln for ln in r.stdout.splitlines() if ln.strip()]
    if len(lines) > limit:
        info["truncated"] = True
        lines = lines[:limit]
    known = set(task_ids or [])
    for ln in lines:
        h, _, rest = ln.partition("\t")
        parts = rest.rsplit("\t", 2)
        subject, author, date = (parts if len(parts) == 3 else [rest, "", ""])
        m = re.match(r"([^\s:]+):\s", subject)
        info["commits"].append({"hash": h, "subject": subject, "author": author, "date": date,
                                "task_id": m.group(1) if m and m.group(1) in known else ""})
    return info


def gather(project_dir, include_logs: bool = False) -> Dict[str, Any]:
    """One plain dict describing the whole run - every format is rendered from this."""
    d = Path(project_dir).expanduser().resolve()
    state_dir = paths.project_state_dir(d)
    state = runs.load_state(d)
    if not isinstance(state, dict):
        raise ExportError(f"Could not read {state_dir / 'state.json'} (missing or not valid JSON).\n"
                          f"  List runs with:  omnicli runs")

    tasks: List[Dict[str, Any]] = []
    counts = {"total": 0, "done": 0, "failed": 0, "skipped": 0, "pending": 0, "running": 0}
    for raw in state.get("tasks") or []:
        if not isinstance(raw, dict):
            continue
        t = dict(raw)
        t["id"] = _s(t.get("id"))
        attempts = [dict(a) for a in (t.get("attempts") or []) if isinstance(a, dict)]
        if include_logs:
            for i, a in enumerate(attempts, start=1):
                a["log"] = read_attempt_log(state_dir / "logs", t["id"], _s(a.get("agent")), i)
        t["attempts"] = attempts
        t["tries"] = len(attempts)
        t["status"] = _s(t.get("status")) or "pending"
        counts["total"] += 1
        counts[t["status"]] = counts.get(t["status"], 0) + 1
        tasks.append(t)

    final = dict(state.get("final") or {}) if isinstance(state.get("final"), dict) else {}
    final["remaining_issues"] = _as_list(final.get("remaining_issues"))
    final["followup_tasks"] = _as_list(final.get("followup_tasks"))
    complete = bool(final.get("complete"))
    phase = _s(state.get("phase")) or "unknown"
    pid = int(_num(state.get("pid")))
    alive = phase == "running" and runs.pid_alive(pid)
    started = _num(state.get("started_at"))
    updated = _num(state.get("updated_at"))
    end = time.time() if alive else (updated or started)
    duration = max(0.0, end - started) if started else 0.0

    report_md = state_dir / "REPORT.md"
    data = {
        "export": {"tool": "omnicli export", "version": __version__, "schema": 1,
                   "exported_at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
                   "include_logs": bool(include_logs)},
        "dir": str(d),
        "state_dir": str(state_dir),
        "logs_dir": str(state_dir / "logs"),
        "report_md": str(report_md) if report_md.exists() else "",
        "project_name": _s(state.get("project_name")) or d.name,
        "goal": _s(state.get("goal")),
        "phase": phase,
        "complete": complete,
        "outcome": "complete" if complete else "incomplete",
        "alive": alive,
        "lead": _s(state.get("lead")),
        "workers": [_s(w) for w in _as_list(state.get("workers"))],
        "round": int(_num(state.get("round"), 1)),
        "started_at": started,
        "updated_at": updated,
        "started_at_iso": _iso(started),
        "updated_at_iso": _iso(updated),
        "duration_sec": round(duration, 1),
        "plan_summary": _s(state.get("plan_summary")),
        "final": final,
        "counts": counts,
        "tasks": tasks,
        "usage": gather_usage(str(d), since=max(0.0, started - 1) if started else 0.0),
        "git": gather_git(d, [t["id"] for t in tasks]),
        "state_version": state.get("version"),
    }
    return security.redact_structure(data, redact_paths=False, redact_emails=False)
