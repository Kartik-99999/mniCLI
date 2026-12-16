"""
`omnicli logs` - read the team's transcripts: what each AI CLI was asked and what it said.

    omnicli logs [TASK] [-d DIR | --run REF] [--agent NAME] [--lead [KIND]]
                 [--prompt] [--stderr] [--list] [--tail N] [--follow] [--json]

Every AI call of a team run is logged in <project>/.omnicli/team/logs/:

    <taskid>-<agent>-<n>.md        worker output for attempt n of a task   (t2-agy-1.md)
    lead-NNN-<kind>-<agent>.md     lead call number NNN (kind: plan|review|final|...)

each with a `.prompt.md` (the prompt) and a `.stderr.log` (stderr) sibling sharing the
stem. Task ids and user-defined agent names may contain dashes (`r2-t1`, `my-bot`), so
names are parsed against the known agent ids and the task ids in state.json.

Note: `agents.run_agent` streams the `.md` output and `.stderr.log` live as the
child process writes; `--follow` tails whichever stream is selected.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from omnicli import paths, runs
from omnicli.commands._logs_parse import (
    _ATTEMPT_RE,
    _LEAD_RE,
    _SUFFIX_FOR,
    _SUFFIXES,
    DEFAULT_AGENTS,
    KNOWN_LEAD_KINDS,
    STREAM_LABEL,
    STREAMS,
    _known_agent_suffix,
    _result,
    _split_lead_rest,
    collect_entries,
    filter_entries,
    known_agent_names,
    logs_dir_for,
    match_attempts,
    newest_entry,
    parse_log_stem,
    split_log_filename,
    state_tasks,
)
from omnicli.commands._logs_view import (
    _detail_lines,
    _in_progress,
    _missing_note,
    _public,
    _read,
    _short,
    entry_header,
    fmt_ago,
    fmt_duration,
    fmt_size,
    follow_logs,
    print_list,
    show_entries,
    tail_text,
)
from omnicli.ui import BADGE_INFO, BADGE_WARN, c_bold, c_dim, c_magenta

NAMES = ["logs"]

__all__ = [
    "DEFAULT_AGENTS", "KNOWN_LEAD_KINDS", "NAMES", "STREAMS", "STREAM_LABEL",
    "_ATTEMPT_RE", "_LEAD_RE", "_SUFFIXES", "_SUFFIX_FOR", "_detail_lines",
    "_fail", "_in_progress", "_known_agent_suffix", "_missing_note", "_public",
    "_read", "_resolve_task", "_result", "_short", "_split_lead_rest",
    "add_parser", "collect_entries", "entry_header", "filter_entries", "fmt_ago",
    "fmt_duration", "fmt_size", "follow_logs", "handler", "known_agent_names",
    "logs_dir_for", "match_attempts", "newest_entry", "parse_log_stem",
    "print_list", "resolve_run_dir", "show_entries", "split_log_filename",
    "state_tasks", "tail_text",
]


def add_parser(subparsers) -> None:
    """Register the `logs` CLI subparser."""
    p = subparsers.add_parser(
        "logs",
        help="Read the team's transcripts: prompts, outputs and stderr of every AI call",
        description="Show the logs of an `omnicli team` run. With no TASK and no --lead, lists every log.",
    )
    p.add_argument("task", nargs="?", metavar="TASK", help="Show every attempt for this task id (e.g. t2)")
    p.add_argument("-d", "--dir", help="Project directory of the run (default: current dir, else the most recent run)")
    p.add_argument("--run", metavar="REF", help="Pick a run from `omnicli runs` (index, path or name)")
    p.add_argument("--agent", metavar="NAME", help="Only logs from this AI CLI (claude, codex, agy, ...)")
    p.add_argument("--lead", nargs="?", const="", default=None, metavar="KIND",
                   help="Show the lead's calls (optionally one kind: plan, review, final), newest last")
    p.add_argument("--prompt", action="store_true", help="Show the prompt that was sent instead of the output")
    p.add_argument("--stderr", action="store_true", help="Show the agent's stderr instead of the output")
    p.add_argument("--list", action="store_true", help="Table of log files (the default with no TASK / --lead)")
    p.add_argument("--tail", type=int, default=None, metavar="N", help="Only the last N lines of each file")
    p.add_argument("-f", "--follow", action="store_true",
                   help="Follow the newest log (of TASK, if given) as it grows; Ctrl-C to stop")
    p.add_argument("--json", action="store_true", help="Machine-readable output")
    p.set_defaults(func=handler)


def resolve_run_dir(args) -> Tuple[Optional[Path], str]:
    """-d DIR, else --run REF, else cwd (if it holds a team run), else the most recent run."""
    d = getattr(args, "dir", None)
    if d:
        p = Path(d).expanduser().resolve()
        if not p.is_dir():
            return None, f"{d} is not a directory."
        return p, ""
    ref = getattr(args, "run", None)
    if ref:
        rec = runs.find_run(ref)
        if not rec:
            return None, f"No team run matches '{ref}'. See your runs with: omnicli runs"
        return Path(rec["dir"]), ""
    cwd = Path.cwd()
    if (paths.project_state_dir(cwd) / "state.json").exists():
        return cwd.resolve(), ""
    rec = runs.most_recent_run()
    if rec:
        return Path(rec["dir"]), ""
    return None, 'No team runs found yet. Start one with: omnicli team "<goal>" -d DIR'


def _resolve_task(ref: str, state: Optional[Dict], entries: List[Dict]) -> Tuple[Optional[str], List[str]]:
    ids: List[str] = []
    for t in state_tasks(state):
        if str(t["id"]) not in ids:
            ids.append(str(t["id"]))
    for e in entries:
        if e["role"] == "task" and e["task"] not in ids:
            ids.append(e["task"])
    if ref in ids:
        return ref, ids
    low = [i for i in ids if i.lower() == ref.lower()]
    return (low[0] if low else None), ids


def _fail(msg: str, as_json: bool, code: int = 1) -> int:
    if as_json:
        print(json.dumps({"error": msg}))
    else:
        print(f"{BADGE_WARN} {msg}")
    return code


def handler(args) -> int:
    """CLI handler for `omnicli logs`."""
    as_json = bool(getattr(args, "json", False))
    tail = getattr(args, "tail", None)
    task_ref = getattr(args, "task", None)
    lead = getattr(args, "lead", None)
    agent = getattr(args, "agent", None)
    follow = bool(getattr(args, "follow", False))
    want_list = bool(getattr(args, "list", False))

    if tail is not None and tail < 0:
        return _fail("--tail needs a number of lines (0 or more).", as_json, 2)
    if task_ref and lead is not None:
        return _fail("Use either TASK or --lead, not both (lead calls are not tied to one task).", as_json, 2)
    if follow and (as_json or want_list):
        return _fail("--follow streams plain text; drop --json / --list.", as_json, 2)

    streams = [s for s, on in (("prompt", getattr(args, "prompt", False)),
                               ("stderr", getattr(args, "stderr", False))) if on] or ["output"]

    project, err = resolve_run_dir(args)
    if project is None:
        return _fail(err, as_json)
    state = runs.load_state(project)
    logs_dir = logs_dir_for(project)
    if state is None and not logs_dir.is_dir():
        return _fail(f'No team run in {project}. Start one with: omnicli team "<goal>" -d {project}', as_json)

    known_agents = known_agent_names(state)
    entries = collect_entries(logs_dir, state, known_agents)
    name = (state or {}).get("project_name") or project.name

    task_id = None
    if task_ref:
        task_id, valid = _resolve_task(task_ref, state, entries)
        if task_id is None:
            ids = ", ".join(valid) if valid else "(none yet)"
            return _fail(f"No task '{task_ref}' in {name}. Valid task ids: {ids}", as_json)

    if follow:
        def pick() -> Optional[Dict]:
            found = collect_entries(logs_dir, runs.load_state(project), known_agents)
            return newest_entry(filter_entries(found, task=task_id, agent=agent, lead=lead))

        recs: Dict[str, Dict] = {}

        def header(e: Dict) -> str:
            st = runs.load_state(project)
            all_e = collect_entries(logs_dir, st, known_agents)
            recs.update(match_attempts(all_e, st))
            return entry_header(e, recs.get(e["stem"]), _in_progress(e, st, all_e))

        return follow_logs(pick, logs_dir, stream=streams[0], tail=tail,
                           max_seconds=getattr(args, "follow_max_seconds", None),
                           poll=float(getattr(args, "follow_poll", 0.5) or 0.5), header=header)

    selected = filter_entries(entries, task=task_id, agent=agent, lead=lead)
    agents_seen = sorted({e["agent"] for e in entries if e["agent"]})
    records = match_attempts(entries, state)

    if want_list or (task_id is None and lead is None):
        if as_json:
            print(json.dumps([_public(e) for e in selected], indent=2))
            return 0
        if not entries:
            print(f"{BADGE_INFO} No logs yet for {name} ({logs_dir}).")
            print(c_dim(f"They appear as soon as the team starts: omnicli resume {project}"))
            return 0
        if not selected:
            print(f"{BADGE_WARN} No logs match those filters. Agents in this run: {', '.join(agents_seen) or '-'}")
            return 1
        print_list(selected, f"Logs · {name} ({len(selected)} of {len(entries)} calls)")
        first_task = next((e["task"] for e in entries if e["role"] == "task"), "t1")
        print(c_dim(f"Read one: omnicli logs {first_task}   lead calls: omnicli logs --lead   "
                    f"live: omnicli logs --follow"))
        print(c_dim(f"Files: {logs_dir}"))
        return 0

    if task_id is not None:
        if not selected:
            if as_json:
                print("[]")
                return 0
            mine = [e for e in entries if e["role"] == "task" and e["task"] == task_id]
            if mine and agent:
                ran = ", ".join(sorted({e["agent"] for e in mine}))
                print(f"{BADGE_WARN} {task_id} has no logs from '{agent}' (it ran on: {ran}).")
                return 1
            status = next((t.get("status") for t in state_tasks(state) if t["id"] == task_id), None)
            print(f"{BADGE_INFO} {task_id} has no logs yet" + (f" (status: {status})." if status else "."))
            return 0
        selected = sorted(selected, key=lambda e: (e["attempt"] or 0, e["started"]))
        if not as_json:
            title = next((t.get("title") for t in state_tasks(state) if t["id"] == task_id), "")
            n = len(selected)
            print()
            print(c_bold(task_id + (f" - {title}" if title else "")) +
                  c_dim(f"  ({n} attempt{'s' if n != 1 else ''}, {name})"))
            print()
        show_entries(selected, streams, tail, state, entries, records, as_json)
        return 0

    if not selected:
        if as_json:
            print("[]")
            return 0
        leads = [e for e in entries if e["role"] == "lead"]
        if not leads:
            print(f"{BADGE_INFO} No lead calls logged yet for {name}.")
            return 0
        kinds = ", ".join(sorted({e["lead_kind"] for e in leads}))
        who = ", ".join(sorted({e["agent"] for e in leads}))
        print(f"{BADGE_WARN} No lead calls match. Kinds in this run: {kinds}; lead agents: {who}.")
        return 1
    selected = sorted(selected, key=lambda e: (e["call"] or 0, e["started"]))
    if not as_json:
        what = f"lead {lead} calls" if lead else "lead calls"
        print()
        print(c_bold(c_magenta(what)) + c_dim(f"  ({len(selected)}, {name}, newest last)"))
        print()
    show_entries(selected, streams, tail, state, entries, records, as_json)
    return 0
