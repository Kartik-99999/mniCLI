"""
Command Line Interface for OmniCLI: The Universal CLI Orchestrator.
Connects all command-line tools on the device to complete projects from a single command.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from omnicli import __version__
from omnicli.ui import (
    BADGE_INFO,
    BADGE_SUCCESS,
    BADGE_WARN,
    Colors,
    badge,
    c_bold,
    c_cyan,
    c_dim,
    c_green,
    c_magenta,
    c_red,
    c_yellow,
    colorize,
    print_banner,
    print_panel,
    print_table,
)

if TYPE_CHECKING:
    from omnicli.engine import ExecutionEngine
    from omnicli.models import Pipeline, Step
    from omnicli.planner import ProjectPlanner
    from omnicli.recipes import RecipeManager
    from omnicli.scanner import CliScanner


def __getattr__(name: str) -> Any:
    """Lazily resolve heavy orchestration symbols so CLI startup stays fast."""
    if name == "ExecutionEngine":
        from omnicli.engine import ExecutionEngine
        return ExecutionEngine
    if name in ("Pipeline", "Step"):
        from omnicli import models
        return getattr(models, name)
    if name == "ProjectPlanner":
        from omnicli.planner import ProjectPlanner
        return ProjectPlanner
    if name == "RecipeManager":
        from omnicli.recipes import RecipeManager
        return RecipeManager
    if name == "CliScanner":
        from omnicli.scanner import CliScanner
        return CliScanner
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def handle_scan(args, scanner: CliScanner):
    """Scans device CLIs and prints an interactive inventory table."""
    force = getattr(args, "refresh", False)
    category_filter = getattr(args, "category", None)

    print(f"\n{BADGE_INFO} Scanning device command-line tools (refresh={force})...")
    tools_dict = scanner.scan(force_refresh=force)
    installed = scanner.get_installed()

    if category_filter:
        tools_list = [t for t in installed if t.category == category_filter]
        title = f"Installed CLIs in Category '{category_filter}' ({len(tools_list)})"
    else:
        tools_list = installed
        title = f"Discovered Installed CLIs on Device ({len(installed)} / {len(tools_dict)})"

    # Sort by category and name
    tools_list.sort(key=lambda t: (t.category, t.name))

    headers = ["Tool", "Category", "Version / Status", "Path"]
    rows = []
    for t in tools_list:
        v_str = t.version or "installed"
        if len(v_str) > 35:
            v_str = v_str[:32] + "..."
        p_str = t.path
        if len(p_str) > 35:
            p_str = "..." + p_str[-32:]
        rows.append([
            c_bold(c_cyan(t.name)),
            c_dim(t.category),
            v_str,
            c_dim(p_str),
        ])

    print_table(headers, rows, title=title)
    print(f"{c_green('✓')} All {len(installed)} CLIs are indexed and ready to orchestrate in pipelines.\n")


def handle_project(args, scanner: CliScanner):
    """Builds and executes an ordered project pipeline from a single high-level command or intent."""
    intent = " ".join(args.goal).strip()
    if not intent:
        print(f"{badge('warn', stream=sys.stderr)} Please provide a project goal or instruction.", file=sys.stderr)
        print("Example: omnicli project 'create a react app with tailwind and git repo'", file=sys.stderr)
        return 1

    project_name = getattr(args, "name", None)
    target_dir = getattr(args, "dir", None) or os.getcwd()
    auto_approve = getattr(args, "yes", False)

    from omnicli.planner import ProjectPlanner

    print(f"\n{BADGE_INFO} Analyzing single project command: {c_bold(c_cyan(repr(intent)))}")
    planner = ProjectPlanner(scanner=scanner)
    pipeline = planner.plan_project_intent(intent, project_name=project_name, target_dir=target_dir)

    # Print plan outline
    print(f"\n{c_bold('Execution Plan for Project:')} {c_green(pipeline.name)}")
    print(f"{c_dim('Description:')} {pipeline.description}")
    print(f"{c_dim('Target Directory:')} {pipeline.working_dir or target_dir}\n")

    headers = ["Step #", "CLI Tool", "Command", "Description"]
    rows = []
    for idx, s in enumerate(pipeline.steps, start=1):
        cmd_prev = s.command
        if len(cmd_prev) > 45:
            cmd_prev = cmd_prev[:42] + "..."
        rows.append([
            str(idx),
            c_bold(c_magenta(s.cli)),
            cmd_prev,
            s.description or s.name,
        ])
    print_table(headers, rows, title="Ordered CLI Execution Sequence")

    # Prompt user unless --yes
    if not auto_approve:
        try:
            choice = input(f"{c_bold(c_yellow('Execute this multi-CLI project plan now? [Y/n]: '))}").strip().lower()
            if choice and choice not in ["y", "yes"]:
                print(f"{BADGE_INFO} Execution cancelled by user.")
                return 0
        except KeyboardInterrupt:
            print(f"\n{BADGE_INFO} Execution cancelled.")
            return 0

    from omnicli.engine import ExecutionEngine

    engine = ExecutionEngine(scanner=scanner)
    result = engine.run(pipeline, working_dir=pipeline.working_dir or target_dir, parallel=getattr(args, "parallel", False))
    return 0 if result.success else 1


def handle_chain(args, scanner: CliScanner):
    """Runs commands in sequential order passing outputs dynamically."""
    from omnicli.engine import ExecutionEngine
    from omnicli.planner import ProjectPlanner

    chain_parts = args.commands
    # Join if multiple
    chain_str = " ".join(chain_parts) if isinstance(chain_parts, list) else str(chain_parts)

    print(f"\n{BADGE_INFO} Orchestrating CLI chain: {c_cyan(chain_str)}")
    planner = ProjectPlanner(scanner=scanner)
    pipeline = planner.parse_chain_notation(chain_str)

    engine = ExecutionEngine(scanner=scanner)
    result = engine.run(pipeline)
    return 0 if result.success else 1


_TOML_ESC_MAP = {
    '"': '"',
    "\\": "\\",
    "b": "\b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
}
_TOML_ESC_RE = re.compile(r'\\(["\\bfnrt]|u[0-9a-fA-F]{4}|U[0-9a-fA-F]{8})')


def _decode_toml_basic_str(raw_inner: str) -> str:
    def _sub(match: re.Match) -> str:
        tok = match.group(1)
        if tok in _TOML_ESC_MAP:
            return _TOML_ESC_MAP[tok]
        return chr(int(tok[1:], 16))

    return _TOML_ESC_RE.sub(_sub, raw_inner)


def _split_toml_top_level(inner: str) -> List[str]:
    parts: List[str] = []
    buf: List[str] = []
    q = ""
    depth = 0
    esc = False
    for ch in inner:
        if esc:
            buf.append(ch)
            esc = False
            continue
        if ch == "\\" and q == '"':
            buf.append(ch)
            esc = True
            continue
        if q:
            buf.append(ch)
            if ch == q:
                q = ""
            continue
        if ch in ('"', "'"):
            q = ch
            buf.append(ch)
        elif ch in ("[", "{"):
            depth += 1
            buf.append(ch)
        elif ch in ("]", "}"):
            depth -= 1
            buf.append(ch)
        elif ch == "," and depth == 0:
            item = "".join(buf).strip()
            if item:
                parts.append(item)
            buf.clear()
        else:
            buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _parse_toml_scalar(raw: str) -> Any:
    s = raw.strip()
    if s in ("true", "false"):
        return s == "true"
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        return _decode_toml_basic_str(s[1:-1])
    if len(s) >= 2 and s[0] == "'" and s[-1] == "'":
        return s[1:-1]
    if s.startswith("[") and s.endswith("]"):
        inner = s[1:-1].strip()
        return [_parse_toml_scalar(p) for p in _split_toml_top_level(inner)] if inner else []
    if s.startswith("{") and s.endswith("}"):
        obj: Dict[str, Any] = {}
        inner = s[1:-1].strip()
        if inner:
            for part in _split_toml_top_level(inner):
                kv = _split_toml_kv(part)
                if kv is None:
                    continue
                k_raw, v_raw = kv
                key_parts = _split_toml_key(k_raw)
                if not key_parts:
                    raise ValueError(f"empty TOML inline-table key in {part!r}")
                cur = obj
                for k_seg in key_parts[:-1]:
                    nxt = cur.setdefault(k_seg, {})
                    if not isinstance(nxt, dict):
                        raise ValueError(f"TOML key conflict on segment {k_seg!r}")
                    cur = nxt
                cur[key_parts[-1]] = _parse_toml_scalar(v_raw)
        return obj
    try:
        return int(s, 0)
    except ValueError:
        try:
            return float(s)
        except ValueError:
            return s


def _strip_toml_comment(line: str) -> str:
    q = ""
    esc = False
    for idx, ch in enumerate(line):
        if esc:
            esc = False
            continue
        if ch == "\\" and q == '"':
            esc = True
            continue
        if q:
            if ch == q:
                q = ""
            continue
        if ch in ('"', "'"):
            q = ch
        elif ch == "#":
            return line[:idx]
    return line


def _split_toml_kv(text: str) -> Optional[Tuple[str, str]]:
    """Split a TOML key = value line on the first unquoted '='."""
    q = ""
    esc = False
    for idx, ch in enumerate(text):
        if esc:
            esc = False
            continue
        if ch == "\\" and q == '"':
            esc = True
            continue
        if q:
            if ch == q:
                q = ""
            continue
        if ch in ('"', "'"):
            q = ch
        elif ch == "=":
            return text[:idx], text[idx + 1:]
    return None


def _split_toml_key(k_raw: str) -> List[str]:
    """Split a TOML dotted key path, preserving quotes, escapes, whitespace, and empty quoted keys."""
    segments: List[str] = []
    buf: List[str] = []
    q = ""
    esc = False
    for ch in k_raw:
        if esc:
            buf.append(ch)
            esc = False
            continue
        if ch == "\\" and q == '"':
            buf.append(ch)
            esc = True
            continue
        if q:
            buf.append(ch)
            if ch == q:
                q = ""
            continue
        if ch in ('"', "'"):
            q = ch
            buf.append(ch)
        elif ch == ".":
            segments.append("".join(buf))
            buf.clear()
        else:
            buf.append(ch)
    segments.append("".join(buf))

    parts: List[str] = []
    for raw_seg in segments:
        seg = raw_seg.strip()
        if len(seg) >= 2 and seg[0] == '"' and seg[-1] == '"':
            parts.append(_decode_toml_basic_str(seg[1:-1]))
        elif len(seg) >= 2 and seg[0] == "'" and seg[-1] == "'":
            parts.append(seg[1:-1])
        elif seg:
            parts.append(seg)
    return parts


def _bracket_balance(text: str) -> int:
    """Return net [ / { nesting depth outside string literals for multiline TOML values."""
    q = ""
    esc = False
    depth = 0
    for ch in text:
        if esc:
            esc = False
            continue
        if ch == "\\" and q == '"':
            esc = True
            continue
        if q:
            if ch == q:
                q = ""
            continue
        if ch in ('"', "'"):
            q = ch
        elif ch in ("[", "{"):
            depth += 1
        elif ch in ("]", "}"):
            depth -= 1
    return depth


def _load_toml(content: str) -> Dict[str, Any]:
    """Load TOML via stdlib tomllib (3.11+), tomli, or pure Python 3.9 pipeline subset fallback."""
    try:
        import tomllib
        return tomllib.loads(content)
    except ImportError:
        try:
            import tomli
            return tomli.loads(content)
        except ImportError:
            pass

    logical_lines: List[str] = []
    pending_parts: List[str] = []
    pending_depth = 0
    for raw_line in content.splitlines():
        stripped = _strip_toml_comment(raw_line).strip()
        if not stripped:
            continue
        if pending_parts:
            pending_parts.append(stripped)
            pending_depth += _bracket_balance(stripped)
            if pending_depth <= 0:
                logical_lines.append(" ".join(pending_parts))
                pending_parts.clear()
                pending_depth = 0
            continue
        if _split_toml_kv(stripped) is not None and _bracket_balance(stripped) > 0:
            pending_parts.append(stripped)
            pending_depth = _bracket_balance(stripped)
        else:
            logical_lines.append(stripped)
    if pending_parts:
        logical_lines.append(" ".join(pending_parts))

    root: Dict[str, Any] = {}
    target: Dict[str, Any] = root
    for line in logical_lines:
        if line.startswith("[[") and line.endswith("]]"):
            path_parts = _split_toml_key(line[2:-2])
            if not path_parts:
                raise ValueError(f"empty TOML array-of-tables key in {line!r}")
            cur = root
            for part in path_parts[:-1]:
                nxt = cur.setdefault(part, {})
                if isinstance(nxt, list):
                    nxt = nxt[-1]
                cur = nxt
            arr = cur.setdefault(path_parts[-1], [])
            new_item: Dict[str, Any] = {}
            arr.append(new_item)
            target = new_item
            continue
        if line.startswith("[") and line.endswith("]"):
            path_parts = _split_toml_key(line[1:-1])
            if not path_parts:
                raise ValueError(f"empty TOML table key in {line!r}")
            cur = root
            for part in path_parts:
                nxt = cur.setdefault(part, {})
                if isinstance(nxt, list):
                    nxt = nxt[-1]
                cur = nxt
            target = cur
            continue
        kv = _split_toml_kv(line)
        if kv is not None:
            k_raw, v_raw = kv
            key_parts = _split_toml_key(k_raw)
            if not key_parts:
                raise ValueError(f"empty TOML key in {line!r}")
            cur = target
            for part in key_parts[:-1]:
                nxt = cur.setdefault(part, {})
                if not isinstance(nxt, dict):
                    raise ValueError(f"TOML key conflict on segment {part!r}")
                cur = nxt
            cur[key_parts[-1]] = _parse_toml_scalar(v_raw)
    return root


def handle_run(args, scanner: CliScanner):
    """Runs a pipeline definition file (JSON/TOML)."""
    from omnicli.engine import ExecutionEngine
    from omnicli.models import Pipeline

    file_path = Path(args.file).resolve()
    if not file_path.exists():
        print(f"{colorize('Error:', Colors.BRIGHT_RED, stream=sys.stderr)} Pipeline file not found: {file_path}", file=sys.stderr)
        return 1

    try:
        content = file_path.read_text(encoding="utf-8")
        if file_path.suffix in [".json"]:
            data = json.loads(content)
        elif file_path.suffix in [".toml"]:
            data = _load_toml(content)
        else:
            # Fallback json parse
            data = json.loads(content)
        pipeline = Pipeline.from_dict(data)
    except Exception as ex:
        print(f"{colorize('Error:', Colors.BRIGHT_RED, stream=sys.stderr)} Failed to parse pipeline file: {ex}", file=sys.stderr)
        return 1

    engine = ExecutionEngine(scanner=scanner)
    result = engine.run(pipeline, working_dir=args.dir, parallel=getattr(args, "parallel", False))
    return 0 if result.success else 1


def handle_recipe(args, scanner: CliScanner):
    """Manages project recipes."""
    from omnicli.recipes import RecipeManager

    rm = RecipeManager()
    action = args.recipe_action

    if action == "list":
        recipes = rm.list_recipes()
        headers = ["Recipe Name", "Type", "Steps", "Description"]
        rows = []
        for r in recipes:
            rows.append([
                c_bold(c_cyan(r["name"])),
                c_dim(r["type"]),
                str(r["steps_count"]),
                r["description"],
            ])
        print_table(headers, rows, title="Available Project Recipes")
        print("To run a recipe, use: omnicli recipe run <name>")
        return 0

    elif action == "run":
        name = args.name
        pipeline = rm.get_pipeline(name)
        if not pipeline:
            print(f"{colorize('Error:', Colors.BRIGHT_RED, stream=sys.stderr)} Recipe '{name}' not found. Run 'omnicli recipe list' to see options.", file=sys.stderr)
            return 1

        print(f"\n{BADGE_INFO} Running recipe: {c_bold(c_cyan(pipeline.name))}")
        from omnicli.engine import ExecutionEngine

        engine = ExecutionEngine(scanner=scanner)
        result = engine.run(pipeline, working_dir=args.dir, parallel=getattr(args, "parallel", False))
        return 0 if result.success else 1

    return 0


def _slugify(text: str, words: int = 4) -> str:
    tokens = re.findall(r"[a-z0-9]+", text.lower())
    stop = {"a", "an", "the", "with", "and", "for", "to", "of", "in", "on", "build", "create", "make", "me"}
    picked = [t for t in tokens if t not in stop][:words] or ["project"]
    return "-".join(picked)


def handle_team(args, scanner: CliScanner):
    """One command -> a lead AI CLI plans the project and directs the other AI CLIs until it is complete."""
    from omnicli import conductor as conductor_mod
    from omnicli import runs, settings

    want_json = bool(getattr(args, "json", False))
    status_stream = sys.stderr if want_json else sys.stdout

    def fail(msg: str, target=None, code: int = 1) -> int:
        # Keep --json stdout restricted to the single JSON summary payload.
        print(msg, file=status_stream)
        if want_json:
            plain = re.sub(r"\x1b\[[0-9;]*m", "", msg)
            print(json.dumps({"dir": str(target) if target else None, "phase": None, "complete": False,
                              "exit_code": code,
                              "tasks": {"done": 0, "failed": 0, "skipped": 0, "pending": 0, "total": 0},
                              "report": None, "calls": 0, "minutes": 0.0, "error": plain},
                             allow_nan=False), flush=True)
        return code

    goal = " ".join(args.goal or []).strip()
    resume = bool(args.resume)
    if getattr(args, "continue_run", False):
        if goal:
            return fail(f"{badge('warn', stream=status_stream)} -c/--continue resumes your most recent unfinished run and takes no goal. "
                        "Start a new run without -c, or pick a run with: omnicli resume")
        resume = True
        if not args.dir:
            rec = runs.most_recent_run(unfinished_only=True)
            if not rec:
                return fail(f"{badge('info', stream=status_stream)} No unfinished team run to continue. Start one with: "
                            'omnicli team "<goal>" -d DIR')
            if rec.get("alive"):
                return fail(f"{badge('warn', stream=status_stream)} The most recent run ({rec['dir']}) is still running in process "
                            f"{rec.get('pid')}. Check it with: omnicli status", rec["dir"])
            args.dir = rec["dir"]
            proj_lbl = rec.get("project_name") or Path(rec["dir"]).name
            print(f"{badge('info', stream=status_stream)} Continuing {colorize(proj_lbl, Colors.BOLD, stream=status_stream)} "
                  f"({rec.get('phase', '?')})", file=status_stream)

    if not goal and not resume:
        return fail(f"{badge('warn', stream=status_stream)} Give the team a goal, e.g.:\n"
                    '  omnicli team "build a todo web app with a FastAPI backend, SQLite and tests" -d ./todo-app')

    if args.dir:
        target = Path(args.dir).expanduser().resolve()
    elif resume:
        target = Path.cwd().resolve()
    else:
        target = (Path.cwd() / _slugify(goal)).resolve()

    if target in (Path.home().resolve(), Path("/").resolve()):
        return fail(f"{colorize('Refusing to run:', Colors.BRIGHT_RED, stream=status_stream)} {target} is your home/root directory. Point --dir at a project folder.",
                    target)

    from omnicli.teamopts import build_team_config

    name = (getattr(args, "name", None) or "").strip() or None
    try:
        cfg = build_team_config(args, goal=goal, project_dir=target, resume=resume, project_name=name)
    except ValueError as ex:
        return fail(f"{colorize('Error:', Colors.BRIGHT_RED, stream=status_stream)} {ex}", target)
    print(f"{badge('info', stream=status_stream)} Project directory: {colorize(str(target), Colors.BOLD, stream=status_stream)}",
          file=status_stream)
    team = conductor_mod.Conductor(cfg)
    rc = team.run()
    if want_json:  # exactly one JSON object, always the last stdout line
        print(json.dumps(team.result_summary(rc)), flush=True)
    return rc

KNOWN_SUBCOMMANDS = {
    "project", "plan", "start",
    "chain", "pipe",
    "scan", "inventory", "list-clis",
    "run", "exec",
    "recipe",
    "team", "crew", "conduct",
}


def _known_subcommands() -> set:
    from omnicli.commands import command_names
    return KNOWN_SUBCOMMANDS | command_names()


def main(argv: Optional[List[str]] = None) -> int:
    args_list = sys.argv[1:] if argv is None else argv

    # Transparent Normal CLI Passthrough Mode:
    # If the user runs `omnicli git status` or `omnicli npm test` or `omnicli docker ps`,
    # execute it directly as a normal CLI command with OmniCLI tracking and metrics.
    if args_list and not args_list[0].startswith("-"):
        first_token = args_list[0]
        known = _known_subcommands()
        if first_token == "help":
            if len(args_list) > 1:
                help_target = args_list[1]
                if help_target in known:
                    try:
                        return main([help_target, "--help"])
                    except SystemExit as ex:
                        return int(ex.code or 0)
                if not help_target.startswith("-"):
                    print(
                        f"{colorize('Unknown help topic:', Colors.BRIGHT_RED, stream=sys.stderr)} {help_target}. "
                        "Run 'omnicli --help' to see available commands.",
                        file=sys.stderr,
                    )
                    return 2
            try:
                return main(["--help"])
            except SystemExit as ex:
                return int(ex.code or 0)
        elif first_token not in known:
            # A typo or unknown command (e.g. `omnicli ussage`) - avoid running typos via ExecutionEngine
            import difflib
            import shutil
            if not shutil.which(first_token) and "->" not in " ".join(args_list) and "/" not in first_token:
                guess = difflib.get_close_matches(first_token.lower(), sorted(known), n=1, cutoff=0.6)
                if guess:
                    # Keep non-JSON close-match hints on stdout for CLI caller compat (see tests/test_cmd_chat.py),
                    # while keeping JSON-output typo invocations free of non-JSON stdout noise.
                    want_json_flag = (
                        "--json" in args_list
                        or "--format=json" in args_list
                        or any(
                            args_list[idx] == "--format" and idx + 1 < len(args_list) and args_list[idx + 1] == "json"
                            for idx in range(len(args_list))
                        )
                    )
                    tip_stream = sys.stderr if want_json_flag else sys.stdout
                    print(
                        f"{colorize('Unknown command:', Colors.BRIGHT_RED, stream=tip_stream)} {first_token}. "
                        f"Did you mean: omnicli {guess[0]}"
                        + (" " + " ".join(args_list[1:]) if args_list[1:] else ""),
                        file=tip_stream,
                    )
                    return 2
                print(
                    f"{colorize('Unknown command:', Colors.BRIGHT_RED, stream=sys.stderr)} {first_token}. "
                    "Run 'omnicli --help' to see available commands.",
                    file=sys.stderr,
                )
                return 2
            from omnicli.scanner import CliScanner

            scanner = CliScanner()
            if "->" in " ".join(args_list):
                return handle_chain(argparse.Namespace(commands=args_list), scanner)
            else:
                import shlex
                from omnicli import security as _sec
                from omnicli.engine import ExecutionEngine
                from omnicli.models import Pipeline, Step

                full_cmd = " ".join(shlex.quote(a) for a in args_list)
                step_id = f"run_{_sec.sanitize_id_token(first_token, fallback='cmd')}"
                engine = ExecutionEngine(scanner=scanner)
                pipe = Pipeline(
                    name="direct-run",
                    description=f"Direct execution of '{first_token}'",
                    steps=[
                        Step(
                            id=step_id,
                            name=f"Run {first_token}",
                            cli=first_token,
                            command=full_cmd,
                            description=f"Execute '{full_cmd}'",
                        )
                    ],
                )
                res = engine.run(pipe)
                return 0 if res.success else (res.step_results.get(step_id).exit_code if res.step_results else 1)

    if any(f in args_list for f in ("--version", "-V")) and all(
        a in ("--version", "-V", "--no-banner") for a in args_list
    ):
        print(f"omnicli v{__version__}")
        return 0

    epilog_text = (
        "examples:\n"
        "  omnicli                                        Open interactive team chat (TTY)\n"
        "  omnicli team \"build a todo API\" -d ./app      Plan, build, verify, and review\n"
        "  omnicli status --watch                         Watch live team task dashboard\n"
        "  omnicli office -d ./app                        Open animated local dashboard\n"
        "  omnicli doctor                                 Verify install, git, and AI CLIs\n"
        "  omnicli eval --simulate-routing                Run offline routing evaluation\n"
        "  omnicli git status                             Pass through any local CLI tool\n"
    )
    parser = argparse.ArgumentParser(
        prog="omnicli",
        description="OmniCLI: Connect AI coding CLIs and device tools from one orchestrator.",
        epilog=epilog_text,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("-V", "--version", action="version", version=f"omnicli v{__version__}")
    parser.add_argument("--no-banner", action="store_true", help="Suppress the welcome banner")

    subparsers = parser.add_subparsers(
        dest="subcommand",
        title="subcommands",
        metavar="COMMAND",
        help="Run `omnicli COMMAND --help` for subcommand options",
    )

    # 1. Project command (Single command -> full project orchestration)
    p_proj = subparsers.add_parser(
        "project",
        aliases=["plan", "start"],
        help="Give 1 project command/goal and orchestrate all necessary CLIs to complete it",
    )
    p_proj.add_argument("goal", nargs="+", help="Natural description or goal for the project")
    p_proj.add_argument("-n", "--name", help="Name of the project")
    p_proj.add_argument("-d", "--dir", help="Target directory for the project")
    p_proj.add_argument("-y", "--yes", action="store_true", help="Auto-approve execution without confirmation")
    p_proj.add_argument("-p", "--parallel", action="store_true", help="Execute independent steps concurrently in parallel")

    # 2. Chain command (Inline sequential pipeline)
    p_chain = subparsers.add_parser(
        "chain",
        aliases=["pipe"],
        help="Chain multiple CLIs sequentially with output passing (e.g., 'cmd1 -> cmd2 {prev}')",
    )
    p_chain.add_argument("commands", nargs="+", help="Commands separated by '->'")

    # 3. Scan command (CLI discovery)
    p_scan = subparsers.add_parser(
        "scan",
        aliases=["inventory", "list-clis"],
        help="Scan device and display all discovered CLI tools and their health",
    )
    p_scan.add_argument("-r", "--refresh", action="store_true", help="Force re-scan and update cache")
    p_scan.add_argument("-c", "--category", help="Filter by category (scm, package_manager, runtime, container, build, etc.)")

    # 4. Run command (Execute pipeline file)
    p_run = subparsers.add_parser(
        "run",
        aliases=["exec"],
        help="Run a declarative multi-CLI pipeline configuration file (JSON/TOML)",
    )
    p_run.add_argument("file", help="Path to pipeline file")
    p_run.add_argument("-d", "--dir", help="Working directory")
    p_run.add_argument("-p", "--parallel", action="store_true", help="Execute independent steps concurrently in parallel")

    # 5. Recipe command
    p_rec = subparsers.add_parser("recipe", help="Manage and run multi-CLI project recipes")
    p_rec_subs = p_rec.add_subparsers(dest="recipe_action", metavar="ACTION", required=True)
    p_rec_subs.add_parser("list", help="List all built-in and custom recipes")
    p_rec_run = p_rec_subs.add_parser("run", help="Execute a recipe")
    p_rec_run.add_argument("name", help="Name of recipe to run")
    p_rec_run.add_argument("-d", "--dir", help="Target working directory")
    p_rec_run.add_argument("-p", "--parallel", action="store_true", help="Execute independent steps concurrently in parallel")

    # 6. Team command (lead AI CLI directs the other AI CLIs)
    p_team = subparsers.add_parser(
        "team",
        aliases=["crew", "conduct"],
        help="Give 1 command: a lead AI CLI plans the project and directs the other AI CLIs until it is complete",
    )
    p_team.add_argument("goal", nargs="*", help="What to build (one sentence or a paragraph)")
    p_team.add_argument("-d", "--dir", help="Project directory (default: a new folder named after the goal)")
    p_team.add_argument("--plan-only", action="store_true", help="Only make and save the plan; run it later with `omnicli resume`")
    p_team.add_argument("--resume", action="store_true", help="Continue the saved team run in --dir (or current dir)")
    p_team.add_argument("-c", "--continue", dest="continue_run", action="store_true",
                        help="Resume your most recent unfinished team run (no goal or --dir needed)")
    p_team.add_argument("--json", action="store_true",
                        help="After the run, print one JSON summary object as the last line of output")
    from omnicli.teamopts import add_run_options
    add_run_options(p_team)
    p_team.add_argument("--name", help="Project name shown in runs/status/report (default: the lead's choice)")

    # 7+. Pluggable commands: agents, usage, runs/resume/continue, status, logs, doctor,
    #     config/init, undo, export, review  (see omnicli/commands/__init__.py)
    from omnicli.commands import register_all
    register_all(subparsers)

    args = parser.parse_args(args_list)

    # The banner is for people: never print it into pipes, files or JSON output
    # (`omnicli export > run.md`, `$(omnicli config get lead)`, `omnicli status --json | jq`).
    wants_json = bool(
        getattr(args, "json", False)
        or getattr(args, "json_top", False)
        or getattr(args, "format", None) == "json"
        or (args.subcommand in ("profiles", "profile") and getattr(args, "profile_action", None) == "show")
        or (
            args.subcommand == "budget"
            and getattr(args, "max_calls", None) is None
            and getattr(args, "max_minutes", None) is None
        )
    )
    if not args.no_banner and args.subcommand != "--version" and sys.stdout.isatty() and not wants_json:
        print_banner()

    if not args.subcommand:
        # Like `claude`: plain `omnicli` in a terminal opens the chat; anything else gets the help.
        if sys.stdin.isatty() and sys.stdout.isatty():
            from omnicli.commands import chat
            return chat.run(argparse.Namespace(dir=None, lead=None))
        parser.print_help()
        return 0

    # Route subcommands (including aliases); only instantiate CliScanner when needed.
    sub = args.subcommand
    if sub in ["project", "plan", "start", "chain", "pipe", "scan", "inventory", "list-clis",
               "run", "exec", "recipe", "team", "crew", "conduct"]:
        from omnicli.scanner import CliScanner

        scanner = CliScanner()
        if sub in ["project", "plan", "start"]:
            return handle_project(args, scanner)
        elif sub in ["chain", "pipe"]:
            return handle_chain(args, scanner)
        elif sub in ["scan", "inventory", "list-clis"]:
            return handle_scan(args, scanner)
        elif sub in ["run", "exec"]:
            return handle_run(args, scanner)
        elif sub == "recipe":
            return handle_recipe(args, scanner)
        return handle_team(args, scanner)
    elif getattr(args, "func", None) is not None:
        return int(args.func(args) or 0)

    return 0


if __name__ == "__main__":
    sys.exit(main())
