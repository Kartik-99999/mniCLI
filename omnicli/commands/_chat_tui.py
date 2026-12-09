"""Interactive TTY slash-menu input, readline history, and spinner UI for `omnicli chat`."""

from __future__ import annotations

import os
import re
import sys
import threading
import time
from pathlib import Path
from typing import List, Optional, Tuple

from omnicli import paths, security
from omnicli.commands._chat_prompt import LOCAL_COMMANDS, PASSTHROUGH
from omnicli.ui import c_dim

SLASH_DESCRIPTIONS = {
    "agents": "show available AI coding CLIs",
    "build": "start a team build directly",
    "clear": "clear the chat conversation",
    "config": "view or change OmniCLI settings",
    "continue": "continue the latest unfinished run",
    "doctor": "check OmniCLI and agent setup",
    "effort": "choose an AI's reasoning effort",
    "exit": "leave chat",
    "export": "export a run report",
    "help": "show chat commands",
    "lead": "choose the AI that plans and reviews",
    "lead-effort": "choose the lead model's reasoning effort",
    "lead-model": "choose the model used for lead calls",
    "logs": "view agent prompts and output",
    "model": "choose the model used for worker tasks",
    "models": "list models each CLI supports",
    "new": "switch to a new project folder",
    "office": "open the animated live team view",
    "project": "show or switch the project folder",
    "resume": "resume a saved team run",
    "review": "ask an AI to review the project",
    "rewind": "undo a task checkpoint",
    "runs": "list saved team runs",
    "setup": "configure the team and defaults",
    "status": "show live team progress",
    "team": "view, build, or restore a custom team",
    "undo": "undo a task checkpoint",
    "usage": "show agent usage and time",
    "workers": "choose which AIs build tasks",
}
SLASH_COMMAND_ORDER = [
    "model", "team", "status", "office", "workers", "lead", "lead-model", "lead-effort",
    "effort", "build", "help", "models", "setup",
]


def slash_command_matches(line: str, commands=None) -> List[str]:
    """Slash commands available for readline completion at the start of a chat line."""
    if not line.startswith("/") or any(ch.isspace() for ch in line):
        return []
    choices = commands if commands is not None else (LOCAL_COMMANDS | PASSTHROUGH)
    prefix = line.lower()
    priority = {name: index for index, name in enumerate(SLASH_COMMAND_ORDER)}
    ordered = sorted(choices, key=lambda name: (priority.get(name, len(priority)), name))
    return ["/" + name for name in ordered if ("/" + name).startswith(prefix)]


def _readline_command_completer(text: str, state: int):
    if state == 0:
        try:
            import readline
            line = readline.get_line_buffer()
        except Exception:
            return None
        matches = slash_command_matches(line)
        if text:
            matches = [value for value in matches if value.lower().startswith(text.lower())]
        _readline_command_completer.matches = matches
    matches = getattr(_readline_command_completer, "matches", [])
    return matches[state] if state < len(matches) else None


def choose_slash_completion(line: str, matches: List[str], selected: int) -> Optional[str]:
    """Return the completion to insert, or None when Enter should run an exact command."""
    if not matches:
        return None
    candidate = matches[selected % len(matches)]
    if candidate.lower() == line.lower():
        return None
    return candidate + " "


def _menu_rows(matches: List[str], selected: int, width: int, height: int) -> List[str]:
    """Compact command dropdown with a highlighted row and keyboard hints."""
    if not matches:
        return []
    option_rows = max(1, min(8, height - 5))
    start = min(max(0, selected - option_rows + 1), max(0, len(matches) - option_rows))
    shown = matches[start:start + option_rows]
    content_width = max(20, width - 2)
    rows = ["  Slash commands"]
    for offset, command in enumerate(shown):
        index = start + offset
        marker = "›" if index == selected else " "
        label = command.ljust(16)
        description = SLASH_DESCRIPTIONS.get(command[1:], "run this OmniCLI command")
        row = f" {marker} {label} {description}"[:content_width]
        if index == selected and not os.environ.get("NO_COLOR"):
            row = "\033[44m\033[97m" + row.ljust(content_width) + "\033[0m"
        rows.append(row)
    if len(matches) > len(shown):
        rows.append(f"  {start + 1}-{start + len(shown)} of {len(matches)} commands")
    rows.append("  ↑/↓ choose · Enter select · Esc close")
    return rows


def _cell_width(char: str) -> int:
    import unicodedata
    if unicodedata.combining(char):
        return 0
    return 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1


def _input_view(line: str, cursor: int, width: int) -> Tuple[str, int]:
    """Horizontal viewport for the single-row input; return visible text and caret column."""
    prefix = [0]
    for char in line:
        prefix.append(prefix[-1] + _cell_width(char))
    cursor_width = prefix[cursor]
    left_target = max(0, cursor_width - width + 1)
    left = 0
    while left < cursor and prefix[left + 1] <= left_target:
        left += 1
    right = left
    while right < len(line) and prefix[right + 1] - prefix[left] <= width:
        right += 1
    return line[left:right], cursor_width - prefix[left]


def read_chat_line(prompt: str) -> str:
    """Read a chat line with an inline, arrow-selectable slash-command menu on TTYs."""
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        return input(prompt)
    try:
        import codecs
        import readline
        import shutil
        import termios
        import tty
    except Exception:
        return input(prompt)

    fd = sys.stdin.fileno()
    try:
        original = termios.tcgetattr(fd)
    except Exception:
        return input(prompt)
    prompt_width = len(re.sub(r"\x1b\[[0-9;]*m", "", prompt))
    line, cursor = "", 0
    selected, last_matches, menu_hidden = 0, [], False
    history_index, saved_line = None, ""
    width, height = shutil.get_terminal_size((100, 24))
    decoder = codecs.getincrementaldecoder("utf-8")()

    def read_char():
        while True:
            raw = os.read(fd, 1)
            if not raw:
                return ""
            char = decoder.decode(raw)
            if char:
                return char

    def matches_now():
        return [] if menu_hidden else slash_command_matches(line)

    def render():
        nonlocal selected, last_matches
        matches = matches_now()
        if matches != last_matches:
            selected = 0
        last_matches = matches
        available = max(1, width - prompt_width - 1)
        visible, caret = _input_view(line, cursor, available)
        rows = _menu_rows(matches, selected, width, height)
        sys.stdout.write("\r\033[J" + prompt + visible)
        for row in rows:
            sys.stdout.write("\r\n" + row)
        if rows:
            sys.stdout.write("\033[{}A".format(len(rows)))
        sys.stdout.write("\r")
        if prompt_width + caret:
            sys.stdout.write("\033[{}C".format(prompt_width + caret))
        sys.stdout.flush()

    def clear_and_finish(text: str):
        sys.stdout.write("\r\033[J" + prompt + text + "\r\n")
        sys.stdout.flush()

    def read_escape():
        import select
        if not select.select([fd], [], [], 0.08)[0]:
            return "ESC"
        first = os.read(fd, 1).decode("ascii", "ignore")
        if first != "[":
            return "ESC"
        sequence = ""
        while len(sequence) < 4:
            if not select.select([fd], [], [], 0.08)[0]:
                break
            char = os.read(fd, 1).decode("ascii", "ignore")
            sequence += char
            if char.isalpha() or char == "~":
                break
        return "[" + sequence

    try:
        tty.setraw(fd)
        render()
        while True:
            char = read_char()
            if char in ("\r", "\n"):
                matches = matches_now()
                completion = choose_slash_completion(line, matches, selected)
                if completion is not None:
                    line = completion
                    cursor = len(line)
                    menu_hidden = False
                    render()
                    continue
                clear_and_finish(line)
                if line:
                    readline.add_history(line)
                return line
            if char == "\x03":
                clear_and_finish("")
                raise KeyboardInterrupt
            if char == "\x04":
                if not line:
                    clear_and_finish("")
                    raise EOFError
                if cursor < len(line):
                    line = line[:cursor] + line[cursor + 1:]
            elif char == "\x1b":
                key = read_escape()
                matches = matches_now()
                if key == "ESC":
                    menu_hidden = bool(matches)
                elif key == "[A":
                    if matches:
                        selected = (selected - 1) % len(matches)
                    else:
                        history_index = max(1, (history_index or readline.get_current_history_length() + 1) - 1)
                        saved_line = line if history_index == readline.get_current_history_length() else saved_line
                        line = readline.get_history_item(history_index) or ""
                        cursor = len(line)
                elif key == "[B":
                    if matches:
                        selected = (selected + 1) % len(matches)
                    elif history_index is not None:
                        history_index += 1
                        if history_index > readline.get_current_history_length():
                            history_index, line = None, saved_line
                        else:
                            line = readline.get_history_item(history_index) or ""
                        cursor = len(line)
                elif key == "[C":
                    cursor = min(len(line), cursor + 1)
                elif key == "[D":
                    cursor = max(0, cursor - 1)
                elif key in ("[H", "[1~"):
                    cursor = 0
                elif key in ("[F", "[4~"):
                    cursor = len(line)
                elif key == "[3~" and cursor < len(line):
                    line = line[:cursor] + line[cursor + 1:]
                menu_hidden = False if key != "ESC" else menu_hidden
            elif char == "\t":
                matches = matches_now()
                if matches:
                    line = matches[selected] + " "
                    cursor = len(line)
                    menu_hidden = False
            elif char in ("\x7f", "\x08"):
                if cursor:
                    line = line[:cursor - 1] + line[cursor:]
                    cursor -= 1
                menu_hidden = False
            elif char == "\x01":
                cursor = 0
            elif char == "\x05":
                cursor = len(line)
            elif char == "\x15":
                line, cursor = "", 0
                menu_hidden = False
            elif char == "\x17":
                left = line[:cursor].rstrip()
                cut = len(left.rsplit(" ", 1)[0]) if " " in left else 0
                line = line[:cut] + line[cursor:]
                cursor = cut
                menu_hidden = False
            elif char.isprintable():
                line = line[:cursor] + char + line[cursor:]
                cursor += len(char)
                history_index = None
                menu_hidden = False
            render()
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, original)


class _Spinner:
    """Simple animated TTY status spinner."""

    def __init__(self, label: str, enabled: bool):
        self.label, self.enabled = label, enabled
        self._stop = threading.Event()
        self._t: Optional[threading.Thread] = None

    def __enter__(self):
        if self.enabled:
            self._t = threading.Thread(target=self._spin, daemon=True)
            self._t.start()
        return self

    def _spin(self):
        frames, start, i = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏", time.time(), 0
        while not self._stop.wait(0.12):
            sys.stdout.write(f"\r{c_dim(frames[i % len(frames)] + ' ' + self.label + f' {int(time.time() - start)}s')}")
            sys.stdout.flush()
            i += 1

    def __exit__(self, *exc):
        self._stop.set()
        if self._t:
            self._t.join()
            sys.stdout.write("\r\x1b[2K")
            sys.stdout.flush()
        return False


def _enable_history() -> None:
    try:
        import atexit
        import readline
        home = security.ensure_private_dir(paths.omni_home(), mode=0o700)
        hist = home / "chat_history"
        if hist.exists() and not os.path.islink(str(hist)):
            try:
                os.chmod(str(hist), 0o600)
            except OSError:
                pass
        try:
            readline.read_history_file(str(hist))
        except Exception:
            pass
        readline.set_history_length(1000)
        readline.set_completer(_readline_command_completer)
        readline.set_completer_delims(" \t\n")
        if "libedit" in (readline.__doc__ or "").lower():
            readline.parse_and_bind("bind ^I rl_complete")
        else:
            readline.parse_and_bind("tab: complete")
        atexit.register(lambda: _save_history(readline, hist))
    except Exception:
        pass


def _save_history(readline, hist: Path) -> None:
    try:
        if os.path.islink(str(hist)):
            return
        readline.write_history_file(str(hist))
        os.chmod(str(hist), 0o600)
    except Exception:
        pass
