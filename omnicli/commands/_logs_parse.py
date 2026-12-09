"""Log filename parsing, collection, filtering, and attempt matching for `omnicli logs`."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from omnicli import paths, security

STREAMS = ("output", "prompt", "stderr")
# Order matters: ".prompt.md" must be tried before the plain ".md".
_SUFFIXES = ((".prompt.md", "prompt"), (".stderr.log", "stderr"), (".md", "output"))
_SUFFIX_FOR = {stream: suffix for suffix, stream in _SUFFIXES}
STREAM_LABEL = {"output": "output", "prompt": "prompt", "stderr": "stderr"}

DEFAULT_AGENTS = ("claude", "codex", "agy", "muse")
KNOWN_LEAD_KINDS = ("plan", "review", "final")

_LEAD_RE = re.compile(r"^lead-(\d+)-(.+)$")
_ATTEMPT_RE = re.compile(r"^(.+)-(\d+)$")


def split_log_filename(name: str) -> Optional[Tuple[str, str]]:
    """'t2-agy-1.prompt.md' -> ('t2-agy-1', 'prompt'). None for files that are not logs."""
    for suffix, stream in _SUFFIXES:
        if name.endswith(suffix) and len(name) > len(suffix):
            return name[: -len(suffix)], stream
    return None


def _result(role: str, task: str = "", agent: str = "", attempt: Optional[int] = None,
            call: Optional[int] = None, lead_kind: str = "") -> Dict:
    return {"role": role, "task": task, "agent": agent, "attempt": attempt, "call": call, "lead_kind": lead_kind}


def _known_agent_suffix(rest: str, agents: Sequence[str]) -> Optional[str]:
    """Longest known agent `a` such that rest == '<something>-<a>'."""
    best = None
    for a in agents:
        if a and rest.endswith("-" + a) and len(rest) > len(a) + 1:
            if best is None or len(a) > len(best):
                best = a
    return best


def _split_lead_rest(rest: str, agents: Sequence[str]) -> Tuple[str, str]:
    """'review-claude' -> ('review', 'claude'), using known agents, then known kinds."""
    a = _known_agent_suffix(rest, agents)
    if a:
        return rest[: -(len(a) + 1)], a
    for k in KNOWN_LEAD_KINDS:
        if rest.startswith(k + "-") and len(rest) > len(k) + 1:
            return k, rest[len(k) + 1:]
    if "-" in rest:
        k, a = rest.split("-", 1)
        return k, a
    return rest, ""


def parse_log_stem(stem: str, known_agents: Iterable[str] = (), known_tasks: Iterable[str] = ()) -> Dict:
    """Classify a log stem (file name without .md / .prompt.md / .stderr.log)."""
    agents = [a for a in known_agents if a]
    tasks = set(t for t in known_tasks if t)

    m = _LEAD_RE.match(stem)
    if m and _known_agent_suffix(m.group(2), agents):
        kind, agent = _split_lead_rest(m.group(2), agents)
        return _result("lead", agent=agent, call=int(m.group(1)), lead_kind=kind)

    m2 = _ATTEMPT_RE.match(stem)
    splits: List[Tuple[str, str]] = []
    if m2:
        prefix = m2.group(1)
        splits = [(prefix[:i], prefix[i + 1:]) for i, ch in enumerate(prefix)
                  if ch == "-" and 0 < i < len(prefix) - 1]

        def score(split: Tuple[str, str]) -> Tuple:
            task, agent = split
            a_known, t_known = agent in agents, task in tasks
            return (a_known and t_known, a_known, t_known, len(agent) if a_known else -len(agent))

        evidenced = [s for s in splits if s[1] in agents or s[0] in tasks]
        if evidenced:
            task, agent = max(evidenced, key=score)
            return _result("task", task=task, agent=agent, attempt=int(m2.group(2)))

    if m:
        kind, agent = _split_lead_rest(m.group(2), agents)
        return _result("lead", agent=agent, call=int(m.group(1)), lead_kind=kind)

    if splits:
        task, agent = splits[-1]
        return _result("task", task=task, agent=agent, attempt=int(m2.group(2)))  # type: ignore[union-attr]

    return _result("other")


def known_agent_names(state: Optional[Dict]) -> List[str]:
    """Agent ids from the adapter config plus every agent named in state.json."""
    names: List[str] = []
    try:
        from omnicli import agents as ag
        names.extend(ag.load_agent_specs().keys())
    except Exception:
        names.extend(DEFAULT_AGENTS)
    if state:
        names.append(str(state.get("lead") or ""))
        names.extend(str(w) for w in (state.get("workers") or []))
        for t in state.get("tasks") or []:
            names.append(str(t.get("assignee") or ""))
            names.append(str(t.get("agent_used") or ""))
            names.extend(str(a.get("agent") or "") for a in (t.get("attempts") or []) if isinstance(a, dict))
    seen, out = set(), []
    for n in names:
        if n and n not in seen:
            seen.add(n)
            out.append(n)
    return out


def state_tasks(state: Optional[Dict]) -> List[Dict]:
    """Return validated task dicts from `state.json`."""
    return [t for t in ((state or {}).get("tasks") or []) if isinstance(t, dict) and t.get("id")]


def logs_dir_for(project_dir) -> Path:
    """Return `<project>/.omnicli/team/logs`."""
    return paths.project_state_dir(project_dir) / "logs"


def collect_entries(logs_dir: Path, state: Optional[Dict] = None,
                    known_agents: Optional[Sequence[str]] = None) -> List[Dict]:
    """One entry per log stem (output + prompt + stderr siblings), oldest first."""
    logs_dir = Path(logs_dir)
    if logs_dir.is_symlink() or not logs_dir.is_dir():
        return []
    if known_agents is None:
        known_agents = known_agent_names(state)
    known_tasks = [str(t["id"]) for t in state_tasks(state)]

    groups: Dict[str, Dict[str, Tuple[Path, os.stat_result]]] = {}
    try:
        with os.scandir(logs_dir) as it:
            for entry in it:
                split = split_log_filename(entry.name)
                if not split:
                    continue
                try:
                    if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                        continue
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                groups.setdefault(split[0], {})[split[1]] = (Path(entry.path), st)
    except OSError:
        return []

    entries = []
    for stem, files in groups.items():
        info = parse_log_stem(stem, known_agents, known_tasks)
        mtimes = [st.st_mtime for _, st in files.values()]
        started = files["prompt"][1].st_mtime if "prompt" in files else (min(mtimes) if mtimes else 0.0)
        if info["role"] == "lead":
            kind = "lead:" + (info["lead_kind"] or "?")
        else:
            kind = info["role"]
        e = {"stem": stem, "kind": kind}
        e.update(info)
        for stream in STREAMS:
            e[stream] = str(files[stream][0]) if stream in files else None
        e["sizes"] = {s: (files[s][1].st_size if s in files else None) for s in STREAMS}
        e["size"] = e["sizes"]["output"] or 0
        e["started"] = started
        e["modified"] = max(mtimes) if mtimes else 0.0
        e["result"] = None
        e["duration_sec"] = None
        entries.append(e)

    records = match_attempts(entries, state)
    for e in entries:
        rec = records.get(e["stem"])
        if rec:
            e["result"] = rec.get("result")
            e["duration_sec"] = rec.get("duration_sec")
    entries.sort(key=lambda e: (e["started"], e["call"] or 0, e["task"], e["attempt"] or 0, e["stem"]))
    return entries


def match_attempts(entries: List[Dict], state: Optional[Dict]) -> Dict[str, Dict]:
    """Map task-log stems to their state.json attempt records."""
    out: Dict[str, Dict] = {}
    by_task: Dict[str, List[Dict]] = {}
    for e in entries:
        if e["role"] == "task":
            by_task.setdefault(e["task"], []).append(e)
    tasks = {str(t["id"]): t for t in state_tasks(state)}
    for tid, group in by_task.items():
        attempts = [a for a in (tasks.get(tid, {}).get("attempts") or []) if isinstance(a, dict)]
        if not attempts:
            continue
        group.sort(key=lambda e: e["attempt"] or 0)
        used = set()
        pending = []
        for e in group:
            i = (e["attempt"] or 0) - 1
            if 0 <= i < len(attempts) and attempts[i].get("agent") == e["agent"]:
                out[e["stem"]] = attempts[i]
                used.add(i)
            else:
                pending.append(e)
        for e in pending:
            for i, a in enumerate(attempts):
                if i not in used and a.get("agent") == e["agent"]:
                    out[e["stem"]] = a
                    used.add(i)
                    break
    return out


def filter_entries(entries: List[Dict], task: Optional[str] = None, agent: Optional[str] = None,
                   lead: Optional[str] = None) -> List[Dict]:
    """Filter parsed log entries by task id, lead kind, or agent."""
    out = entries
    if task is not None:
        out = [e for e in out if e["role"] == "task" and e["task"] == task]
    if lead is not None:
        out = [e for e in out if e["role"] == "lead" and (not lead or e["lead_kind"].lower() == lead.lower())]
    if agent:
        out = [e for e in out if e["agent"].lower() == agent.lower()]
    return out


def newest_entry(entries: List[Dict]) -> Optional[Dict]:
    """The most recently *started* call (prompt files are written once, when a call starts)."""
    if not entries:
        return None
    return max(entries, key=lambda e: (e["started"], e["call"] or 0, e["attempt"] or 0, e["stem"]))
