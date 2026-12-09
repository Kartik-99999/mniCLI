"""Terminal dashboard rendering helpers for `omnicli status`."""

from __future__ import annotations

import shutil
import textwrap
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional

from omnicli.commands._status_snapshot import (
    _ANSI_RE,
    _clean,
    _q,
    fmt_ago,
    fmt_duration,
)
from omnicli.ui import Colors, c_bold, c_cyan, c_dim, c_green, c_magenta, c_red, c_yellow, colorize

SUMMARY_CHARS = 300
BAR_WIDTH = 20
_CLEAR_SCREEN = "\033[H\033[2J"

# phase -> (badge text, styles)
_PHASES = {
    "planning": ("… PLANNING", (Colors.BOLD, Colors.BRIGHT_BLUE)),
    "planned": ("◆ PLANNED", (Colors.BOLD, Colors.BRIGHT_CYAN)),
    "running": ("⚡ RUNNING", (Colors.BOLD, Colors.BRIGHT_YELLOW)),
    "stopped": ("■ STOPPED", (Colors.BOLD, Colors.BRIGHT_YELLOW)),
    "complete": ("✓ COMPLETE", (Colors.BOLD, Colors.BRIGHT_GREEN)),
    "incomplete": ("◐ INCOMPLETE", (Colors.BOLD, Colors.BRIGHT_YELLOW)),
    "failed": ("✗ FAILED", (Colors.BOLD, Colors.BRIGHT_RED)),
}

_STATUS_COLOR: Dict[str, Callable[[str], str]] = {
    "done": c_green,
    "failed": c_red,
    "running": c_yellow,
    "pending": c_dim,
    "skipped": c_cyan,
}


def _vlen(s: str) -> int:
    return len(_ANSI_RE.sub("", s))


def _pad(s: str, width: int) -> str:
    return s + " " * max(0, width - _vlen(s))


def _trunc(s: str, width: int) -> str:
    s = " ".join(str(s).split())
    if width <= 1:
        return s[:max(width, 0)]
    return s if len(s) <= width else s[: width - 1] + "…"


def _term_width() -> int:
    return max(60, min(140, shutil.get_terminal_size((100, 24)).columns))


def phase_badge(phase: str) -> str:
    """Colorized status badge for a run phase."""
    text, styles = _PHASES.get(phase, (f"? {phase.upper()}", (Colors.BOLD,)))
    return colorize(f"[{text}]", *styles)


def progress_bar(counts: Dict, width: int = BAR_WIDTH, interrupted: bool = False) -> str:
    """Render compact ASCII progress bar with counts."""
    total, done = counts.get("total", 0), counts.get("done", 0)
    if total <= 0:
        return "[" + c_dim("-" * width) + "] no tasks planned yet"
    filled = int(round(width * done / float(total)))
    if done and not filled:
        filled = 1
    if done < total:
        filled = min(filled, width - 1)
    bar = "[" + c_green("#" * filled) + c_dim("-" * (width - filled)) + "]"
    parts = [f"{done}/{total} done"]
    if counts.get("failed"):
        parts.append(c_red(f"{counts['failed']} failed"))
    if counts.get("running"):
        parts.append(c_yellow(f"{counts['running']} {'interrupted' if interrupted else 'running'}"))
    if counts.get("skipped"):
        parts.append(c_dim(f"{counts['skipped']} skipped"))
    return bar + " " + " · ".join(parts)


def _table_lines(headers: List[str], rows: List[List[str]]) -> List[str]:
    """Like ui.print_table but measures visible width, so mixed colours stay aligned."""
    widths = [_vlen(h) for h in headers]
    for r in rows:
        for i, cell in enumerate(r):
            widths[i] = max(widths[i], _vlen(cell))
    last = len(headers) - 1
    out = ["  " + "  ".join(colorize(h if i == last else _pad(h, widths[i]), Colors.BOLD, Colors.BRIGHT_WHITE)
                            for i, h in enumerate(headers)),
           colorize("  " + "  ".join("─" * w for w in widths), Colors.DIM)]
    for r in rows:
        out.append(("  " + "  ".join(_pad(cell, widths[i]) for i, cell in enumerate(r))).rstrip())
    return out


def _label(name: str) -> str:
    return c_dim(f"{name:<9}")


def _wrap(text: str, width: int, indent: int = 11, max_lines: int = 6) -> List[str]:
    text = " ".join(_clean(text).split())
    if not text:
        return []
    return textwrap.wrap(text, width=max(20, width - indent), max_lines=max_lines, placeholder=" …")


def render(snap: Dict, width: Optional[int] = None, now: Optional[float] = None) -> str:
    """Render a terminal status dashboard string from a status snapshot."""
    width = width or _term_width()
    now = time.time() if now is None else now
    d = snap["dir"]
    pad = " " * 11
    lines: List[str] = [""]

    name = snap["project_name"] or Path(d).name
    lines.append(f"  {c_bold(c_cyan(name))}  {c_dim(d)}")
    goal = _wrap(snap["goal"], width)
    if goal:
        lines.append(f"  {_label('Goal')}{goal[0]}")
        lines += [pad + g for g in goal[1:]]

    phase = snap["phase"]
    if snap["alive"]:
        liveness = c_green("● live") + f" (pid {snap['pid']})"
    elif snap["interrupted"]:
        liveness = c_red("interrupted") + " — continue with " + c_bold(f"omnicli resume {_q(d)}")
    elif phase in ("planned", "stopped"):
        liveness = c_dim(f"continue with `omnicli resume {_q(d)}`")
    else:
        liveness = ""
    lines.append(f"  {_label('Phase')}{phase_badge(phase)}" + (f"  {liveness}" if liveness else ""))

    workers = ", ".join(c_cyan(w) for w in snap["workers"]) or c_dim("-")
    lines.append(f"  {_label('Lead')}{c_magenta(snap['lead'] or '-')}   {c_dim('Workers')} {workers}"
                 f"   {c_dim('Round')} {snap['round']}")
    lines.append(f"  {_label('Time')}started {fmt_ago(snap['started_at'], now)} · "
                 f"updated {fmt_ago(snap['updated_at'], now)}")
    lines.append("")
    lines.append(f"  {progress_bar(snap['counts'], interrupted=snap['interrupted'])}")

    tasks = snap["tasks"]
    if tasks:
        lines.append("")
        cells = []
        for t in tasks:
            status = t["status"]
            if status == "running" and not snap["alive"]:
                status_txt = c_red("interrupted")
                time_txt = "-"
            else:
                status_txt = _STATUS_COLOR.get(status, lambda s: s)(status)
                time_txt = fmt_duration(t["duration_sec"]) if t["duration_sec"] else "-"
            cells.append([t["id"], t["title"], c_cyan(t["worker"] or "-"), status_txt, str(t["tries"]),
                          time_txt, t["commit"][:7] or "-"])
        other = sum(max(len(h), max(_vlen(r[i]) for r in cells)) for i, h in
                    enumerate(["ID", "", "Worker", "Status", "Tries", "Time", "Commit"]) if i != 1)
        title_w = max(12, min(60, width - other - 2 - 2 * 6))
        for r in cells:
            r[1] = _trunc(r[1], title_w)
        lines += _table_lines(["ID", "Task", "Worker", "Status", "Tries", "Time", "Commit"], cells)

    agents = snap.get("agents") or []
    if agents:
        lines.append("")
        lines.append(f"  {c_bold('Agents')}")
        state_color = {"working": c_yellow, "reviewing": c_magenta, "interrupted": c_red, "blocked": c_red,
                       "queued": c_cyan, "done": c_green, "idle": c_dim}
        for agent in agents:
            progress = agent["progress"]
            progress_txt = f"{progress['done']}/{progress['total']} tasks done"
            if progress["running"]:
                progress_txt += f" · {progress['running']} active"
            if progress["pending"]:
                progress_txt += f" · {progress['pending']} queued"
            status_fn = state_color.get(agent["status"], c_dim)
            lines.append(f"  {c_cyan(agent['id'])} ({agent['role']}) · {status_fn(agent['status'])} · "
                         f"{c_dim(progress_txt)}")

            current = agent["current_tasks"]
            if current:
                current_txt = ", ".join(f"{t['id']} {t['title']}" for t in current)
                lines.append(f"    Current: {_trunc(current_txt, width - 15)}")
            if agent.get("reviewing_task"):
                review = agent["reviewing_task"]
                lines.append(f"    Reviewing: {review['task_id']} {review['task_title']} by {review['builder'] or '?'}")
            elif agent["status"] == "queued":
                lines.append("    Current: waiting for a task or dependency")

            if agent["latest_output"]:
                lines.append(f"    Latest: {_trunc(agent['latest_output'], width - 13)}")
            if agent["blockers"]:
                for blocker in agent["blockers"]:
                    reason = _trunc(blocker["reason"], width - 21)
                    lines.append(f"    Blocker ({blocker['task_id']}): {reason}")
            completed = agent["completed_work"]
            for item in completed[:3]:
                summary = " ".join(_clean(item["summary"]).split())
                title = _trunc(item["title"], width - len(item["id"]) - 22)
                detail = (" — " + _trunc(summary, width - len(item["id"]) - len(title) - 25)) if summary else ""
                lines.append(f"    Done: {item['id']} {title}{detail}")
            if len(completed) > 3:
                lines.append(f"    Done: and {len(completed) - 3} more task(s)")

    live = snap.get("_live") or {}
    for tid, info in live.items():
        lines.append("")
        if info.get("elapsed") is not None:
            st = "running " + fmt_duration(info["elapsed"])
        else:
            st = "running" if snap["alive"] else "interrupted"
        head = f"  {c_yellow('▸')} {c_bold(tid)} · {c_cyan(info['agent'] or '?')} · attempt {info['attempt']} · {st}"
        if info.get("source") == "stderr":
            head += c_dim("  (stderr)")
        lines.append(head)
        if info["lines"]:
            for line in info["lines"]:
                lines.append("    " + c_dim("│ " + _trunc(line, width - 8)))
        else:
            lines.append("    " + c_dim("│ (no output yet)"))

    final = snap.get("final")
    if final:
        lines.append("")
        complete = bool(final.get("complete"))
        lines.append(f"  {_label('Final')}" + (c_green("complete: yes ✓") if complete else c_yellow("complete: no")))
        summary = " ".join(_clean(str(final.get("summary") or "")).split())
        if summary:
            if len(summary) > SUMMARY_CHARS:
                summary = summary[:SUMMARY_CHARS - 1].rstrip() + "…"
            wrapped = _wrap(summary, width, max_lines=8)
            lines.append(f"  {_label('Summary')}{wrapped[0]}")
            lines += [pad + w for w in wrapped[1:]]
        issues = final.get("remaining_issues")
        n_issues = len(issues) if isinstance(issues, list) else (1 if issues else 0)
        lines.append(f"  {_label('Issues')}" + (c_yellow(f"{n_issues} remaining") if n_issues else c_green("none remaining")))
        lines.append(f"  {_label('Report')}" + (snap["report"] if snap.get("report") else c_dim("(not written yet)")))

    lines.append("")
    lines.append(c_dim(f"  Logs: {snap.get('_logs', '')}"))
    return "\n".join(lines) + "\n"
