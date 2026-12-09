"""
`omnicli export` - save a team run as a shareable document (like Claude Code's /export).

    omnicli export                         # this dir's run (else the most recent) as Markdown on stdout
    omnicli export 2 --format html         # run #2 from `omnicli runs` -> <dir>/.omnicli/team/report.html
    omnicli export -d ./app --format json -o app-run.json
    omnicli export --include-logs -o run.md

Everything comes from files OmniCLI already keeps: the run's state.json, the usage
ledger (token numbers are ESTIMATES: characters / 4), the project's git checkpoints and,
with --include-logs, each task attempt's output log. No AI CLI is called.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Dict

from omnicli import paths, security
from omnicli.commands._export_gather import (
    _MD_BAD_LINK_RE,
    _MD_HTML_RE,
    EXTENSIONS,
    FORMATS,
    GIT_LIMIT,
    LOG_LIMIT,
    TOKEN_NOTE,
    ExportError,
    _as_list,
    _attempt_label,
    _followup_title,
    _iso,
    _k,
    _md_prose,
    _num,
    _q,
    _s,
    _short_time,
    _slug,
    fmt_duration,
    gather,
    gather_git,
    gather_usage,
    read_attempt_log,
    resolve_run_dir,
)
from omnicli.commands._export_html import (
    CSS,
    _anchor,
    _e,
    _html_outcome_pill,
    _html_task,
    _pill,
    _pill_class,
    render_html,
)
from omnicli.commands._export_md import (
    _MD_PIPE_BS_RE,
    _cell,
    _code_span,
    _fence,
    _md_git,
    _md_task,
    _md_usage,
    _outcome_text,
    _quote,
    _task_stats,
    render_md,
)
from omnicli.ui import BADGE_SUCCESS, BADGE_WARN, c_bold, c_dim

NAMES = ["export"]

__all__ = [
    "CSS", "EXTENSIONS", "FORMATS", "GIT_LIMIT", "LOG_LIMIT", "NAMES", "RENDERERS",
    "TOKEN_NOTE", "ExportError", "_MD_BAD_LINK_RE", "_MD_HTML_RE", "_MD_PIPE_BS_RE",
    "_anchor", "_as_list", "_attempt_label", "_cell", "_code_span", "_e", "_fence",
    "_followup_title", "_html_outcome_pill", "_html_task", "_iso", "_k", "_md_git",
    "_md_prose", "_md_task", "_md_usage", "_num", "_outcome_text", "_pill", "_pill_class",
    "_q", "_quote", "_s", "_short_time", "_slug", "_task_stats", "add_parser",
    "default_html_path", "fmt_duration", "gather", "gather_git", "gather_usage",
    "handler", "read_attempt_log", "render", "render_html", "render_json", "render_md",
    "resolve_run_dir",
]


def add_parser(subparsers) -> None:
    """Register the `export` CLI subparser."""
    p = subparsers.add_parser(
        "export",
        help="Export a team run as Markdown, JSON or a self-contained HTML report",
        description="Export an `omnicli team` run (plan, tasks, attempts, reviews, usage, git checkpoints) "
                    "as Markdown, JSON or one self-contained HTML file.",
        epilog="examples:\n"
               "  omnicli export                       Markdown of this dir's run (else the most recent) to stdout\n"
               "  omnicli export 2 --format html       run #2 from `omnicli runs` -> .omnicli/team/report.html\n"
               "  omnicli export -d ./app --format json -o app.json\n"
               "  omnicli export --include-logs -o run.md\n\n"
               "Token numbers are estimates (characters / 4).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("ref", nargs="?", metavar="REF",
                   help="run to export: a number from `omnicli runs`, a directory, or part of its name/goal "
                        "(default: the run in the current dir, else the most recent)")
    p.add_argument("-d", "--dir", metavar="DIR", help="project directory of the run (takes precedence over REF)")
    p.add_argument("--format", choices=FORMATS, default="md", help="output format (default: md)")
    p.add_argument("-o", "--output", metavar="FILE",
                   help="write to FILE (parent dirs are created; '-' = stdout). Default: md/json to stdout, "
                        "html to <dir>/.omnicli/team/report.html")
    p.add_argument("--include-logs", action="store_true",
                   help=f"include each task attempt's output log (each cut to ~{LOG_LIMIT // 1000}k chars)")
    p.set_defaults(func=handler)


def render_json(data: Dict) -> str:
    """Serialize gathered run data as formatted JSON."""
    return json.dumps(data, indent=2, default=str, ensure_ascii=False) + "\n"


RENDERERS = {"md": render_md, "json": render_json, "html": render_html}


def render(data: Dict, fmt: str) -> str:
    """Render gathered run data in the requested format."""
    return RENDERERS[fmt](data)


def _err(msg: str) -> None:
    print(msg, file=sys.stderr)


def _write_stdout(text: str) -> None:
    if not text.endswith("\n"):
        text += "\n"
    try:
        try:
            sys.stdout.write(text)
        except UnicodeEncodeError:
            sys.stdout.flush()
            sys.stdout.buffer.write(text.encode("utf-8"))
        sys.stdout.flush()
    except BrokenPipeError:          # `omnicli export | head` - stop quietly
        try:
            devnull = os.open(os.devnull, os.O_WRONLY)
            os.dup2(devnull, sys.stdout.fileno())
        except Exception:
            pass


def default_html_path(project_dir) -> Path:
    """Default output destination for HTML reports inside the project state folder."""
    return paths.project_state_dir(project_dir) / "report.html"


def handler(args) -> int:
    """CLI handler for `omnicli export`."""
    fmt = getattr(args, "format", None) or "md"
    if fmt not in RENDERERS:
        _err(f"{BADGE_WARN} Unknown format '{fmt}'. Use one of: {', '.join(FORMATS)}")
        return 2
    try:
        project_dir = resolve_run_dir(getattr(args, "ref", None), getattr(args, "dir", None))
        data = gather(project_dir, include_logs=bool(getattr(args, "include_logs", False)))
    except ExportError as ex:
        _err(f"{BADGE_WARN} {ex}")
        return 1
    text = render(data, fmt)

    out = getattr(args, "output", None)
    if out == "-":
        _write_stdout(text)
        return 0
    if out:
        path = Path(out).expanduser()
        if path.is_dir():
            path = path / f"{_slug(data['project_name'])}-omnicli-run.{EXTENSIONS[fmt]}"
    elif fmt == "html":
        path = default_html_path(project_dir)
    else:
        _write_stdout(text)
        return 0

    try:
        security.atomic_write_text(path, text, mode=0o600, private_parent=False)
    except (OSError, security.SecurityError) as ex:
        _err(f"{BADGE_WARN} Could not write {path}: {ex}\n  Try another location:  omnicli export -o <file>")
        return 1
    label = {"md": "Markdown", "json": "JSON", "html": "HTML report"}[fmt]
    print(f"{BADGE_SUCCESS} {label} for {c_bold(data['project_name'])} written to {path.resolve()}")
    if fmt == "html":
        opener = "open " if sys.platform == "darwin" else ""
        print(c_dim(f"  Self-contained - open it in any browser:  {opener}{_q(path.resolve())}"))
    return 0
