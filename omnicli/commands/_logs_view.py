"""Log formatting, transcript display, and `--follow` streaming for `omnicli logs`."""

from __future__ import annotations

import codecs
import json
import os
import sys
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from omnicli import security
from omnicli.commands._logs_parse import STREAM_LABEL, _SUFFIX_FOR, state_tasks
from omnicli.ui import c_bold, c_cyan, c_dim, print_table


def fmt_duration(sec) -> str:
    """Format duration in seconds or minutes for log headers."""
    try:
        sec = float(sec)
    except (TypeError, ValueError):
        return ""
    if sec < 60:
        return f"{sec:.0f}s"
    return f"{sec / 60:.1f} min"


def fmt_size(n: Optional[int]) -> str:
    """Format byte size cleanly."""
    if n is None:
        return "-"
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n / (1024 * 1024):.1f} MB"


def fmt_ago(ts: float, now: Optional[float] = None) -> str:
    """Format relative modification timestamp."""
    if not ts:
        return "-"
    d = max(0.0, (now if now is not None else time.time()) - ts)
    if d < 5:
        return "just now"
    if d < 60:
        return f"{int(d)}s ago"
    if d < 3600:
        return f"{int(d // 60)}m ago"
    if d < 86400:
        return f"{int(d // 3600)}h ago"
    return f"{int(d // 86400)}d ago"


def _short(text: str, limit: int = 100) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def tail_text(text: str, n: Optional[int]) -> Tuple[str, int]:
    """Last n lines of text -> (text, number of hidden lines). n None = everything."""
    if n is None:
        return text, 0
    lines = text.splitlines()
    if len(lines) <= n:
        return text, 0
    kept = lines[len(lines) - n:] if n > 0 else []
    return "\n".join(kept) + ("\n" if kept and text.endswith("\n") else ""), len(lines) - n


def _read(path: Optional[str]) -> Optional[str]:
    if not path:
        return None
    try:
        text, _trunc, _total = security.safe_read_text(path, max_bytes=2_000_000, reject_symlinks=True)
        return security.sanitize_terminal_text(text, allow_newlines=True)
    except (OSError, security.SecurityError):
        return None


def _in_progress(e: Dict, state: Optional[Dict], entries: List[Dict]) -> bool:
    for t in state_tasks(state):
        if t["id"] == e["task"]:
            if t.get("status") != "running":
                return False
            last = max((x["attempt"] or 0) for x in entries if x["role"] == "task" and x["task"] == e["task"])
            return (e["attempt"] or 0) == last
    return False


def entry_header(e: Dict, record: Optional[Dict] = None, in_progress: bool = False) -> str:
    """Format a compact header summarizing a task or lead call entry."""
    if e["role"] == "task":
        parts = [e["task"], e["agent"] or "?", f"attempt {e['attempt']}"]
        if record:
            parts.append("result: " + _short(record.get("result") or "?", 80))
            dur = fmt_duration(record.get("duration_sec"))
            if dur:
                parts.append(dur)
        else:
            parts.append("result: in progress" if in_progress else "result: not recorded")
        return " · ".join(parts)
    if e["role"] == "lead":
        return " · ".join(["lead", e["lead_kind"] or "?", e["agent"] or "?", f"call {e['call']}",
                           fmt_ago(e["modified"])])
    return f"{e['stem']} · {fmt_ago(e['modified'])}"


def _detail_lines(record: Optional[Dict]) -> List[str]:
    if not record:
        return []
    bits = []
    if record.get("exit_code") is not None:
        bits.append(f"exit {record['exit_code']}")
    if record.get("verify_exit") is not None:
        bits.append(f"verify exit {record['verify_exit']}")
    if record.get("files_changed") is not None:
        n = record["files_changed"]
        bits.append(f"{n} file{'' if n == 1 else 's'} changed")
    if record.get("revision"):
        bits.append(f"revision {record['revision']}")
    if record.get("at"):
        bits.append(str(record["at"]))
    lines = [" · ".join(bits)] if bits else []
    if record.get("feedback"):
        lines.append("lead feedback: " + _short(record["feedback"], 200))
    return lines


def _missing_note(e: Dict, stream: str) -> str:
    if stream == "output" and e.get("prompt"):
        return "(no output yet - the call may still be running or was interrupted; try --stderr or --follow)"
    return f"({STREAM_LABEL[stream]} file missing)"


def _public(e: Dict) -> Dict:
    return {k: e[k] for k in ("kind", "task", "agent", "attempt", "call", "lead_kind", "stem", "size",
                              "modified", "started", "result", "duration_sec", "output", "prompt",
                              "stderr", "sizes")}


def print_list(entries: List[Dict], title: str) -> None:
    """Print an aligned table of available log stems and stream sizes."""
    now = time.time()
    rows = []
    for e in entries:
        if e["role"] == "task":
            num = str(e["attempt"])
        elif e["role"] == "lead":
            num = f"call {e['call']}"
        else:
            num = ""
        rows.append([
            e["kind"],
            e["task"] or ("" if e["role"] != "other" else e["stem"]),
            e["agent"],
            num,
            fmt_size(e["sizes"]["output"]),
            fmt_ago(e["modified"], now),
            "✓" if e["output"] else "·",
            "✓" if e["prompt"] else "·",
            "✓" if e["stderr"] else "·",
        ])
    print_table(["Kind", "Task", "Agent", "#", "Size", "Modified", "Out", "Prompt", "Err"], rows, title=title)


def show_entries(entries: List[Dict], streams: Sequence[str], tail: Optional[int], state: Optional[Dict],
                 all_entries: List[Dict], records: Dict[str, Dict], as_json: bool) -> None:
    """Render selected log entries as JSON or terminal text."""
    if as_json:
        out = []
        for e in entries:
            rec = records.get(e["stem"])
            item = _public(e)
            item["header"] = entry_header(e, rec, _in_progress(e, state, all_entries))
            item["record"] = rec
            content = {}
            for s in streams:
                text = _read(e.get(s))
                content[s] = tail_text(text, tail)[0] if text is not None else None
            item["content"] = content
            out.append(item)
        print(json.dumps(out, indent=2))
        return
    for e in entries:
        rec = records.get(e["stem"])
        header = security.sanitize_terminal_text(entry_header(e, rec, _in_progress(e, state, all_entries)))
        print(c_bold(c_cyan("━━ " + header)))
        for line in _detail_lines(rec):
            print(c_dim("   " + security.sanitize_terminal_text(line)))
        for s in streams:
            if len(streams) > 1:
                print(c_dim(f"── {STREAM_LABEL[s]} ──"))
            text = _read(e.get(s))
            if text is None:
                print(c_dim(_missing_note(e, s)))
                continue
            text, hidden = tail_text(text, tail)
            if hidden:
                print(c_dim(f"… {hidden} earlier line{'s' if hidden != 1 else ''} hidden (--tail {tail})"))
            if text.strip():
                print(text.rstrip("\n"))
            elif not hidden:
                print(c_dim(f"(empty {STREAM_LABEL[s]})"))
        print()


def follow_logs(pick: Callable[[], Optional[Dict]], logs_dir: Path, stream: str = "output",
                tail: Optional[int] = None, max_seconds: Optional[float] = None, poll: float = 0.5,
                out=None, header: Callable[[Dict], str] = entry_header) -> int:
    """Print the newest log's `stream` and keep printing what is appended to it."""
    out = out if out is not None else sys.stdout
    logs_dir = Path(logs_dir)
    deadline = time.time() + max_seconds if max_seconds is not None else None

    def emit(text: str) -> None:
        out.write(text)
        out.flush()

    current: Optional[Dict] = None
    pos = 0
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    first_entry = True
    initial = False
    waiting_note = False
    ends_with_newline = True
    emit(c_dim(f"Following {STREAM_LABEL[stream]} in {logs_dir} (Ctrl-C to stop)") + "\n")
    try:
        while True:
            newest = pick()
            if newest is not None and (current is None or newest["stem"] != current["stem"]):
                if current is not None and not ends_with_newline:
                    emit("\n")
                current = newest
                pos = 0
                decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
                initial = first_entry  # --tail trims only what existed before we started
                first_entry = False
                waiting_note = False
                emit(c_bold(c_cyan("━━ " + security.sanitize_terminal_text(header(current)))) + "\n")
            elif current is None and not waiting_note:
                emit(c_dim("(no logs yet - waiting for the first AI call)") + "\n")
                waiting_note = True

            if current is not None:
                try:
                    path = security.resolve_within(logs_dir, current["stem"] + _SUFFIX_FOR[stream], reject_symlinks=True)
                    size = path.stat().st_size
                except (OSError, security.SecurityError):
                    path = None
                    size = None
                if size is None or path is None:
                    if not waiting_note:
                        name_shown = current["stem"] + _SUFFIX_FOR[stream]
                        emit(c_dim(f"(waiting for {name_shown} to appear)") + "\n")
                        waiting_note = True
                else:
                    if size < pos:
                        emit(("" if ends_with_newline else "\n") + c_dim("(file was rewritten)") + "\n")
                        pos = 0
                        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
                    if size > pos:
                        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                        try:
                            fd = os.open(str(path), flags)
                            with os.fdopen(fd, "rb") as fh:
                                fh.seek(pos)
                                data = fh.read(1_000_000)
                        except OSError:
                            data = b""
                        pos += len(data)
                        text = security.sanitize_terminal_text(decoder.decode(data), allow_newlines=True)
                        if initial and tail is not None:
                            text, hidden = tail_text(text, tail)
                            if hidden:
                                emit(c_dim(f"… {hidden} earlier lines hidden") + "\n")
                        if text:
                            emit(text)
                            ends_with_newline = text.endswith("\n")
                initial = False

            if deadline is not None and time.time() >= deadline:
                break
            time.sleep(poll if deadline is None else max(0.0, min(poll, deadline - time.time())))
    except KeyboardInterrupt:
        pass
    if not ends_with_newline:
        emit("\n")
    return 0
