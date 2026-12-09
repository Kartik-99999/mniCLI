"""Markdown renderer for `omnicli export`."""

from __future__ import annotations

import re
from typing import Any, Dict, List

from omnicli.commands._export_gather import (
    TOKEN_NOTE,
    _as_list,
    _attempt_label,
    _followup_title,
    _md_prose,
    _s,
    _short_time,
    fmt_duration,
)

_MD_PIPE_BS_RE = re.compile(r"(\\*)\|")


def _cell(v: Any) -> str:
    """One Markdown table cell: single line, pipes and raw HTML tags escaped."""
    text = " ".join(_md_prose(v).split())
    return _MD_PIPE_BS_RE.sub(lambda m: (m.group(1) * 2) + r"\|", text) or "-"


def _fence(text: str, lang: str = "") -> str:
    """A fenced code block that survives backticks inside the text."""
    longest = max([len(r) for r in re.findall(r"`+", text or "")] + [2])
    f = "`" * max(3, longest + 1)
    return f"{f}{lang}\n{(text or '').rstrip()}\n{f}"


def _code_span(text: str) -> str:
    text = " ".join(_s(text).splitlines())
    longest = max([len(r) for r in re.findall(r"`+", text)] + [0])
    ticks = "`" * (longest + 1)
    pad = " " if text.startswith("`") or text.endswith("`") else ""
    return f"{ticks}{pad}{text}{pad}{ticks}"


def _quote(text: str) -> List[str]:
    return [("> " + ln).rstrip() for ln in _md_prose(text).strip().splitlines()] or ["> (none)"]


def _outcome_text(data: Dict) -> str:
    head = "COMPLETE" if data["complete"] else "INCOMPLETE"
    extra = ", still running" if data.get("alive") else ""
    return f"{head} (phase: {_md_prose(data['phase'])}{extra}) after {_md_prose(data['round'])} round(s)"


def _task_stats(data: Dict) -> str:
    c = data["counts"]
    bits = [f"{c.get('done', 0)} of {c.get('total', 0)} done"]
    for k in ("failed", "skipped", "running", "pending"):
        if c.get(k):
            bits.append(f"{c[k]} {k}")
    return ", ".join(bits)


def render_md(data: Dict) -> str:
    """Render gathered run snapshot to a sanitized Markdown report."""
    lines: List[str] = []
    final = data["final"]
    lines += [f"# {' '.join(_md_prose(data['project_name']).split())} - OmniCLI team run", ""]
    if data["goal"]:
        lines += _quote(data["goal"]) + [""]
    workers = ", ".join(_md_prose(w) for w in data["workers"]) or "-"
    lines += [
        f"- **Outcome:** {_outcome_text(data)}",
        f"- **Lead:** {_md_prose(data['lead']) or '-'} · **Workers:** {workers}",
        f"- **Tasks:** {_task_stats(data)}",
        f"- **Duration:** {fmt_duration(data['duration_sec'])} "
        f"(started {_short_time(data['started_at'])}, last update {_short_time(data['updated_at'])})",
        f"- **Project directory:** {_code_span(data['dir'])}",
        f"- **Exported:** {data['export']['exported_at']} by omnicli export v{data['export']['version']}",
        "",
    ]
    if data.get("alive"):
        lines += ["> **Note:** this run is still in progress - the export is a snapshot.", ""]

    if data["plan_summary"].strip():
        lines += ["## Approach", "", _md_prose(data["plan_summary"]).strip(), ""]
    if _s(final.get("summary")).strip():
        lines += ["## What was built", "", _md_prose(final.get("summary")).strip(), ""]
    if _s(final.get("how_to_run")).strip():
        lines += ["## How to run", "", _fence(_s(final.get("how_to_run"))), ""]

    lines += ["## Tasks", ""]
    if data["tasks"]:
        lines += ["| ID | Title | Worker | Status | Tries | Time | Commit |", "|---|---|---|---|---:|---:|---|"]
        for t in data["tasks"]:
            lines.append("| " + " | ".join([
                _cell(t["id"]), _cell(t.get("title")), _cell(t.get("agent_used") or t.get("assignee")),
                _cell(t["status"]), str(t["tries"]), fmt_duration(t.get("duration_sec")),
                _cell(t.get("commit")),
            ]) + " |")
        lines.append("")
    else:
        lines += ["_No tasks were planned._", ""]

    if data["tasks"]:
        lines += ["## Task details", ""]
        for t in data["tasks"]:
            lines += _md_task(t)

    issues = final.get("remaining_issues") or []
    if issues:
        lines += ["## Remaining issues", ""] + [f"- {' '.join(_md_prose(i).split())}" for i in issues] + [""]
    followups = final.get("followup_tasks") or []
    if followups:
        lines += ["## Follow-up tasks proposed by the lead", ""]
        lines += [f"- {' '.join(_md_prose(_followup_title(f)).split())}" for f in followups] + [""]

    lines += _md_usage(data["usage"])
    lines += _md_git(data["git"])
    lines += ["---", "", f"Full prompts and agent output: {_code_span(data['logs_dir'])}", ""]
    return "\n".join(lines)


def _md_task(t: Dict) -> List[str]:
    lines = [f"### {' '.join(_md_prose(t['id']).split())} - {' '.join(_md_prose(t.get('title')).split())}", ""]
    worker = _md_prose(t.get("agent_used") or t.get("assignee")) or "-"
    assigned = _md_prose(t.get("assignee"))
    worker_txt = worker + (f" (assigned: {assigned})" if assigned and assigned != worker else "")
    commit = _code_span(t["commit"]) if _s(t.get("commit")) else "-"
    lines.append(f"- **Status:** {_md_prose(t['status'])} · **Worker:** {worker_txt} · **Round:** {_md_prose(t.get('round')) or '1'} · "
                 f"**Tries:** {t['tries']} · **Time:** {fmt_duration(t.get('duration_sec'))} · **Commit:** {commit}")
    deps = _as_list(t.get("depends_on"))
    if deps:
        lines.append(f"- **Depends on:** {', '.join(_md_prose(x) for x in deps)}")
    owns = _as_list(t.get("owns"))
    if owns:
        lines.append(f"- **Owns:** {', '.join(_code_span(x) for x in owns)}")
    lines.append("")
    if _s(t.get("instructions")).strip():
        lines += ["**Instructions**", "", _md_prose(t.get("instructions")).strip(), ""]
    if _s(t.get("acceptance")).strip():
        lines += ["**Acceptance**", "", _md_prose(t.get("acceptance")).strip(), ""]
    verify = _s(t.get("verify")).strip()
    if not verify:
        lines += ["**Verify:** _none_", ""]
    elif "\n" in verify:
        lines += ["**Verify:**", "", _fence(verify, "sh"), ""]
    else:
        lines += [f"**Verify:** {_code_span(verify)}", ""]
    if _s(t.get("summary")).strip():
        lines += ["**Result summary**", ""] + _quote(t.get("summary")) + [""]
    if _s(t.get("review_note")).strip():
        lines += [f"**Review note:** {' '.join(_md_prose(t.get('review_note')).split())}", ""]

    attempts = t.get("attempts") or []
    if attempts:
        lines += ["**Attempts**", ""]
        for i, a in enumerate(attempts, start=1):
            bits = [f"{i}. **{_md_prose(a.get('agent')) or '?'}** ({_attempt_label(a)}) - {_md_prose(a.get('result')) or 'no result'}"]
            if a.get("exit_code") is not None:
                bits.append(f"exit {_md_prose(a.get('exit_code'))}")
            if a.get("duration_sec") is not None:
                bits.append(fmt_duration(a.get("duration_sec")))
            if a.get("files_changed") is not None:
                bits.append(f"{_md_prose(a.get('files_changed'))} file(s) changed")
            if a.get("verify_exit") is not None:
                bits.append(f"verify exit {_md_prose(a.get('verify_exit'))}")
            if a.get("at"):
                bits.append(_md_prose(a.get("at")))
            lines.append(" · ".join(bits))
            if _s(a.get("feedback")).strip():
                lines += ["", "   Feedback:", ""] + ["   " + ln for ln in _quote(a.get("feedback"))]
            lines.append("")
        for i, a in enumerate(attempts, start=1):
            log = a.get("log")
            if not isinstance(log, dict):
                continue
            if not log.get("found"):
                lines += [f"_Output log for attempt {i} ({_md_prose(a.get('agent'))}) not found ({_md_prose(log.get('file'))})._", ""]
                continue
            note = f", truncated from {log['chars']:,} chars" if log.get("truncated") else f", {log['chars']:,} chars"
            lines += [f"**Output log - attempt {i} ({_md_prose(a.get('agent'))}{note})**", "", _fence(log.get("text", "")), ""]
    return lines


def _md_usage(u: Dict) -> List[str]:
    lines = ["## Usage (estimated tokens)", ""]
    if not u["by_agent"]:
        lines += ["_No AI calls for this run were found in the usage ledger._", ""]
        return lines
    lines += ["| Agent | Calls | OK | Failed | Time | ~Tokens in | ~Tokens out |",
              "|---|---:|---:|---:|---:|---:|---:|"]
    for name, g in sorted(u["by_agent"].items(), key=lambda kv: -kv[1]["calls"]):
        lines.append(f"| {_cell(name)} | {g['calls']} | {g['ok']} | {g['failed']} | {fmt_duration(g['seconds'])} | "
                     f"~{g['est_tokens_in']:,} | ~{g['est_tokens_out']:,} |")
    tot = u["totals"]
    lines.append(f"| **Total** | **{tot['calls']}** | {tot['ok']} | {tot['failed']} | {fmt_duration(tot['seconds'])} | "
                 f"~{tot['est_tokens_in']:,} | ~{tot['est_tokens_out']:,} |")
    kinds = ", ".join(f"{_md_prose(k or 'other')} {g['calls']}" for k, g in sorted(u["by_kind"].items()))
    lines += ["", f"Calls by kind: {kinds}.", "", f"_{TOKEN_NOTE}_", ""]
    return lines


def _md_git(g: Dict) -> List[str]:
    lines = ["## Git checkpoints", ""]
    if not g["available"]:
        return lines + ["_git is not installed - no checkpoints listed._", ""]
    if not g["repo"]:
        return lines + ["_The project is not a git repository - no checkpoints._", ""]
    if not g["commits"]:
        return lines + ["_No commits yet._", ""]
    lines += ["| Commit | Message | Author | Date |", "|---|---|---|---|"]
    for c in g["commits"]:
        lines.append(f"| {_cell(c['hash'])} | {_cell(c['subject'])} | {_cell(c['author'])} | {_cell(c['date'])} |")
    if g["truncated"]:
        lines += ["", f"_Showing the newest {g['limit']} commits; run `git log` in the project for the rest._"]
    lines.append("")
    return lines
