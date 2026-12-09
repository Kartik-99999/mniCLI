"""
ANSI Terminal UI and formatting engine for OmniCLI.
Zero external dependencies, fast and rich output formatting.
"""

import os
import re
import shutil
import sys
import time
from typing import Dict, List, Optional, Tuple


class Colors:
    RESET = "\033[0m"
    BOLD = "\033[1m"
    DIM = "\033[2m"
    ITALIC = "\033[3m"
    UNDERLINE = "\033[4m"

    BLACK = "\033[30m"
    RED = "\033[31m"
    GREEN = "\033[32m"
    YELLOW = "\033[33m"
    BLUE = "\033[34m"
    MAGENTA = "\033[35m"
    CYAN = "\033[36m"
    WHITE = "\033[37m"

    BRIGHT_BLACK = "\033[90m"
    BRIGHT_RED = "\033[91m"
    BRIGHT_GREEN = "\033[92m"
    BRIGHT_YELLOW = "\033[93m"
    BRIGHT_BLUE = "\033[94m"
    BRIGHT_MAGENTA = "\033[95m"
    BRIGHT_CYAN = "\033[96m"
    BRIGHT_WHITE = "\033[97m"

    BG_BLUE = "\033[44m"
    BG_GREEN = "\033[42m"
    BG_RED = "\033[41m"
    BG_DARK = "\033[100m"


def _supports_color(stream=None) -> bool:
    if os.environ.get("NO_COLOR"):
        return False
    target = sys.stdout if stream is None else stream
    if os.environ.get("FORCE_COLOR", "").strip() not in ("", "0"):
        return True
    if os.environ.get("TERM", "") == "dumb":
        return False
    if not hasattr(target, "isatty"):
        return False
    return bool(target.isatty())


USE_COLOR = _supports_color()
_IMPORT_USE_COLOR = USE_COLOR


def use_color(stream=None) -> bool:
    """Resolve ANSI color enablement dynamically while honoring test overrides on ui.USE_COLOR."""
    if os.environ.get("NO_COLOR"):
        return False
    if USE_COLOR != _IMPORT_USE_COLOR:
        return bool(USE_COLOR)
    return _supports_color(stream)


def colorize(text: str, *styles: str, stream=None) -> str:
    if not use_color(stream):
        return text
    prefix = "".join(styles)
    return f"{prefix}{text}{Colors.RESET}"


def c_green(text: str) -> str:
    return colorize(text, Colors.BRIGHT_GREEN)


def c_red(text: str) -> str:
    return colorize(text, Colors.BRIGHT_RED)


def c_yellow(text: str) -> str:
    return colorize(text, Colors.BRIGHT_YELLOW)


def c_blue(text: str) -> str:
    return colorize(text, Colors.BRIGHT_BLUE)


def c_cyan(text: str) -> str:
    return colorize(text, Colors.BRIGHT_CYAN)


def c_magenta(text: str) -> str:
    return colorize(text, Colors.BRIGHT_MAGENTA)


def c_bold(text: str) -> str:
    return colorize(text, Colors.BOLD)


def c_dim(text: str) -> str:
    return colorize(text, Colors.DIM)


_BADGE_SPECS = {
    "success": ("[✓ DONE]   ", (Colors.BOLD, Colors.BRIGHT_GREEN)),
    "failed": ("[✗ FAILED] ", (Colors.BOLD, Colors.BRIGHT_RED)),
    "running": ("[⚡ RUNNING]", (Colors.BOLD, Colors.BRIGHT_YELLOW)),
    "skip": ("[↷ SKIP]   ", (Colors.DIM, Colors.CYAN)),
    "info": ("[ℹ INFO]   ", (Colors.BRIGHT_BLUE,)),
    "warn": ("[⚠ WARN]   ", (Colors.BRIGHT_YELLOW,)),
}


def badge(kind: str, stream=None) -> str:
    """Render a status badge respecting dynamic NO_COLOR / target stream TTY status."""
    label, styles = _BADGE_SPECS[kind]
    return colorize(label, *styles, stream=stream)


# Pre-rendered badge constants preserved for backward compatibility with existing imports.
BADGE_SUCCESS = colorize("[✓ DONE]   ", Colors.BOLD, Colors.BRIGHT_GREEN)
BADGE_FAILED = colorize("[✗ FAILED] ", Colors.BOLD, Colors.BRIGHT_RED)
BADGE_RUNNING = colorize("[⚡ RUNNING]", Colors.BOLD, Colors.BRIGHT_YELLOW)
BADGE_SKIP = colorize("[↷ SKIP]   ", Colors.DIM, Colors.CYAN)
BADGE_INFO = colorize("[ℹ INFO]   ", Colors.BRIGHT_BLUE)
BADGE_WARN = colorize("[⚠ WARN]   ", Colors.BRIGHT_YELLOW)


def print_banner():
    banner = f"""
{Colors.BRIGHT_CYAN}  ██████╗ ███╗   ███╗███╗   ██╗██╗ ██████╗██╗     ██╗
 ██╔═══██╗████╗ ████║████╗  ██║██║██╔════╝██║     ██║
 ██║   ██║██╔████╔██║██╔██╗ ██║██║██║     ██║     ██║
 ██║   ██║██║╚██╔╝██║██║╚██╗██║██║██║     ██║     ██║
 ╚██████╔╝██║ ╚═╝ ██║██║ ╚████║██║╚██████╗███████╗██║
  ╚═════╝ ╚═╝     ╚═╝╚═╝  ╚═══╝╚═╝ ╚═════╝╚══════╝╚═╝{Colors.RESET}
 {Colors.DIM}Universal CLI Orchestrator & Multi-Tool Project Conductor{Colors.RESET}
"""
    if not use_color(sys.stdout):
        banner = "\n=== OmniCLI: Universal Multi-Tool Conductor ===\n"
    print(banner)


def print_panel(content: str, title: Optional[str] = None, style: str = Colors.CYAN):
    lines = content.strip().split("\n")
    max_len = max((visible_len(l) for l in lines), default=40)
    if title:
        max_len = max(max_len, visible_len(title) + 4)
    term_cols = shutil.get_terminal_size((80, 24)).columns
    max_width = max(36, min(100, term_cols))
    width = min(max(max_len + 4, 40), max_width)

    horiz = "─" * (width - 2)
    t_str = ""
    if title:
        max_title = max(0, width - 6)
        if visible_len(title) > max_title:
            plain_title = _ANSI_RE.sub("", str(title))
            safe_title = (plain_title[: max(0, max_title - 3)] + "...") if max_title >= 3 else plain_title[:max_title]
        else:
            safe_title = str(title)
        t_str = f" {safe_title} " if safe_title else ""
    t_len = visible_len(t_str)
    left_bar = "─" * 2
    right_bar = "─" * max(0, (width - 2 - 2 - t_len))

    top = f"{colorize('┌' + left_bar + t_str + right_bar + '┐', style, Colors.BOLD)}"
    bot = f"{colorize('└' + horiz + '┘', style)}"

    print(top)
    inner_w = width - 4
    for line in lines:
        vis = visible_len(line)
        pad = inner_w - vis
        if pad < 0:
            plain = _ANSI_RE.sub("", str(line))
            line = plain[: max(0, inner_w - 3)] + "..." if inner_w >= 3 else plain[:inner_w]
            pad = max(0, inner_w - len(line))
        border_l = colorize("│ ", style)
        border_r = colorize(" │", style)
        print(f"{border_l}{line}{' ' * pad}{border_r}")
    print(bot)


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def visible_len(text: str) -> int:
    """Printed width of text, ignoring ANSI colour codes."""
    return len(_ANSI_RE.sub("", str(text)))


def pad_visible(text: str, width: int) -> str:
    text = str(text)
    return text + " " * max(0, width - visible_len(text))


def print_table(headers: List[str], rows: List[List[str]], title: Optional[str] = None):
    if not rows:
        print(c_dim("(No data)"))
        return

    col_widths = [visible_len(h) for h in headers]
    for row in rows:
        for idx, cell in enumerate(row):
            if idx < len(col_widths):
                col_widths[idx] = max(col_widths[idx], visible_len(cell))

    # Print title if provided
    if title:
        print(f"\n{c_bold(c_cyan(title))}")

    # Separator
    sep_line = "  " + "  ".join("─" * w for w in col_widths)
    header_line = "  " + "  ".join(
        colorize(pad_visible(h, col_widths[i]), Colors.BOLD, Colors.BRIGHT_WHITE)
        for i, h in enumerate(headers)
    )

    print(header_line)
    print(colorize(sep_line, Colors.DIM))

    for row in rows:
        cells = []
        for i, h in enumerate(headers):
            val = str(row[i]) if i < len(row) else ""
            cells.append(pad_visible(val, col_widths[i]))
        print("  " + "  ".join(cells))
    print()


def print_step_header(index: int, total: int, step_id: str, cli: str, desc: str):
    prefix = colorize(f"[{index}/{total}]", Colors.BOLD, Colors.BRIGHT_BLUE)
    cli_tag = colorize(f"<{cli}>", Colors.BOLD, Colors.BRIGHT_MAGENTA)
    desc_str = colorize(desc or step_id, Colors.BOLD, Colors.WHITE)
    print(f"\n{prefix} {cli_tag} {desc_str}")


def print_step_command(cmd: str):
    print(f"  {colorize('$', Colors.DIM, Colors.CYAN)} {colorize(cmd, Colors.DIM)}")


def print_step_output_line(cli: str, line: str):
    tag = colorize(f"[{cli}]", Colors.DIM, Colors.CYAN)
    print(f"  {tag} {line.rstrip()}")
