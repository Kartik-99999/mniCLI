"""
`omnicli status` - a snapshot of one team run, like Claude Code's /status.

    omnicli status                    current dir's run, else the most recent run
    omnicli status 2                  run #2 from `omnicli runs` (or a dir / name / goal fragment)
    omnicli status -d ~/code/app      the run in that project directory
    omnicli status --watch [SECONDS]  live agent dashboard: tasks, output, blockers and completed work
    omnicli status --json             machine-readable snapshot

Everything comes from the run's own <dir>/.omnicli/team/state.json plus its logs/;
nothing here calls an AI CLI.
"""

from __future__ import annotations

import datetime
import json
import sys
import time
from typing import Callable, Optional, Tuple

from omnicli import runs
from omnicli.commands._status_render import (
    _CLEAR_SCREEN,
    _PHASES,
    _STATUS_COLOR,
    BAR_WIDTH,
    SUMMARY_CHARS,
    _label,
    _pad,
    _table_lines,
    _term_width,
    _trunc,
    _vlen,
    _wrap,
    phase_badge,
    progress_bar,
    render,
)
from omnicli.commands._status_snapshot import (
    _ANSI_RE,
    _CTRL_RE,
    COUNT_KEYS,
    TAIL_LINES,
    _clean,
    _float,
    _has_state,
    _int,
    _q,
    _task_blockers,
    build_snapshot,
    find_active_review,
    find_latest_agent_log,
    find_task_log,
    fmt_ago,
    fmt_duration,
    resolve_run,
    tail_lines,
    to_json,
)
from omnicli.paths import project_state_dir
from omnicli.ui import c_dim

NAMES = ["status"]

DEFAULT_WATCH_SECONDS = 3.0
MIN_WATCH_SECONDS = 0.2

__all__ = [
    "BAR_WIDTH", "COUNT_KEYS", "DEFAULT_WATCH_SECONDS", "MIN_WATCH_SECONDS",
    "NAMES", "SUMMARY_CHARS", "TAIL_LINES", "_ANSI_RE", "_CLEAR_SCREEN", "_CTRL_RE",
    "_PHASES", "_STATUS_COLOR", "_clean", "_float", "_has_state", "_int", "_label",
    "_pad", "_parse_watch", "_q", "_table_lines", "_task_blockers", "_term_width",
    "_trunc", "_vlen", "_wrap", "add_parser", "build_snapshot", "find_active_review",
    "find_latest_agent_log", "find_task_log", "fmt_ago", "fmt_duration", "handler",
    "phase_badge", "progress_bar", "render", "resolve_run", "run", "runs", "tail_lines",
    "to_json",
]


def add_parser(subparsers) -> None:
    """Register the `status` CLI subparser."""
    p = subparsers.add_parser(
        "status",
        help="Show the live team dashboard: agents, tasks, output, blockers and completed work",
        description="Show progress of a team run. Picks -d DIR, else REF, else the run in the current "
                    "directory, else the most recent run.",
    )
    p.add_argument("ref", nargs="?", default=None,
                   help="Which run: its number in `omnicli runs`, a directory, or part of its name/goal")
    p.add_argument("-d", "--dir", default=None, help="Project directory of the run")
    # no type= so `omnicli status --watch myproj` can treat 'myproj' as REF instead of erroring
    p.add_argument("--watch", nargs="?", const=DEFAULT_WATCH_SECONDS, default=None, metavar="SECONDS",
                   help=f"Redraw every SECONDS (default {DEFAULT_WATCH_SECONDS:g}) until the run stops; Ctrl-C to quit")
    p.add_argument("--json", action="store_true", help="Print a JSON snapshot instead of the dashboard")
    p.set_defaults(func=handler)


def handler(args) -> int:
    """CLI handler for `omnicli status`."""
    return run(args)


def _parse_watch(args) -> Tuple[Optional[float], str]:
    """(seconds or None, error). A non-number after --watch is treated as REF."""
    raw = getattr(args, "watch", None)
    if raw is None:
        return None, ""
    secs = _float(raw)
    if secs is None:
        if isinstance(raw, str) and not getattr(args, "ref", None) and raw.lower() not in ("nan", "inf", "-inf"):
            args.ref = raw
            secs = DEFAULT_WATCH_SECONDS
        else:
            return None, f"--watch expects a number of seconds, got '{raw}'. Example: omnicli status --watch 5"
    if secs <= 0:
        return None, f"--watch needs a positive number of seconds, got '{raw}'. Example: omnicli status --watch 5"
    return max(secs, MIN_WATCH_SECONDS), ""


def run(args, out=None, err=None, max_frames: Optional[int] = None,
        sleep: Callable[[float], None] = time.sleep, cwd: Optional[str] = None,
        width: Optional[int] = None) -> int:
    """Render one status snapshot or watch loop cleanly."""
    out = out or sys.stdout
    err = err or sys.stderr
    interval, problem = _parse_watch(args)
    if problem:
        print(problem, file=err)
        return 2

    project_dir, problem = resolve_run(getattr(args, "ref", None), getattr(args, "dir", None), cwd=cwd)
    if project_dir is None:
        print(problem, file=err)
        return 1

    as_json = bool(getattr(args, "json", False))
    is_tty = bool(getattr(out, "isatty", lambda: False)())
    frames = 0
    try:
        while True:
            state = runs.load_state(project_dir)
            if state is None:
                print(f"Could not read {project_state_dir(project_dir) / 'state.json'} (missing or corrupt).\n"
                      f"  List runs with: omnicli runs", file=err)
                return 1
            snap = build_snapshot(project_dir, state)
            if as_json:
                # one object; with --watch, one compact object per line (JSON Lines)
                out.write(json.dumps(to_json(snap), indent=None if interval else 2) + "\n")
            elif interval and is_tty:
                out.write(_CLEAR_SCREEN + render(snap, width) +
                          c_dim(f"  watching every {interval:g}s · Ctrl-C to stop") + "\n")
            else:
                if frames:
                    stamp = datetime.datetime.now().strftime("%H:%M:%S")
                    w = width or _term_width()
                    out.write(c_dim(f"── {stamp} " + "─" * max(4, w - 12)) + "\n")
                out.write(render(snap, width))
            out.flush()
            frames += 1
            if not interval or not snap["alive"]:
                if interval and not as_json:
                    why = "the run was interrupted" if snap["interrupted"] else f"phase is {snap['phase']}"
                    out.write(c_dim(f"  watch ended: {why}") + "\n")
                return 0
            if max_frames is not None and frames >= max_frames:
                return 0
            sleep(interval)
    except KeyboardInterrupt:
        try:
            out.write("\n")
            out.flush()
        except Exception:
            pass
        return 0
