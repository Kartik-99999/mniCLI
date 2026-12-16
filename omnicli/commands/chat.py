"""
`omnicli chat` (and plain `omnicli` in a terminal) - talk to OmniCLI like a chatbot.

    you › build a todo app with FastAPI and SQLite
    you › why did t2 fail?
    you › add dark mode to the frontend
    you › /status

Plain text goes to the lead AI (read-only): it answers questions about the current
project and, when you ask for code to be built or changed, proposes a team run that you
confirm before anything starts. Inspect/utility `/commands` run immediately without an AI
call (while `/build`, `/review`, `/continue`, and `/resume` launch the AI team/reviewer),
and `!cmd` runs a shell command in the project folder.
"""

from __future__ import annotations

import argparse
import datetime
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from omnicli import paths, runs, security, settings
from omnicli.commands._chat_prompt import (
    _IMAGE_REF_RE,
    _PATH_RE,
    _WORD,
    ACTION_RE,
    AI_ALLOWED_COMMANDS,
    AI_COMMAND_SCHEMA,
    AI_CONFIG_SUBCOMMANDS,
    AI_CONFIRM_COMMANDS,
    DIR_COMMANDS,
    HELP,
    HISTORY_TURNS,
    IMAGE_EXTS,
    LOCAL_COMMANDS,
    PASSTHROUGH,
    TURN_CHARS,
    _slug,
    build_chat_prompt,
    default_project,
    find_image_paths,
    parse_reply,
    sanitize_command,
    suggest,
    summarize_state,
)
from omnicli.commands._chat_tui import (
    SLASH_COMMAND_ORDER,
    SLASH_DESCRIPTIONS,
    _Spinner,
    _cell_width,
    _enable_history,
    _input_view,
    _menu_rows,
    _readline_command_completer,
    _save_history,
    choose_slash_completion,
    read_chat_line,
    slash_command_matches,
)
from omnicli.ui import (
    BADGE_FAILED,
    BADGE_INFO,
    BADGE_WARN,
    c_bold,
    c_cyan,
    c_dim,
    c_green,
    c_magenta,
    c_yellow,
)

NAMES = ["chat"]

__all__ = [
    "ACTION_RE", "AI_ALLOWED_COMMANDS", "AI_COMMAND_SCHEMA",
    "AI_CONFIG_SUBCOMMANDS", "AI_CONFIRM_COMMANDS", "DIR_COMMANDS", "HELP",
    "HISTORY_TURNS", "IMAGE_EXTS", "LOCAL_COMMANDS", "NAMES", "PASSTHROUGH",
    "SLASH_COMMAND_ORDER", "SLASH_DESCRIPTIONS", "TURN_CHARS", "_IMAGE_REF_RE",
    "_PATH_RE", "_Spinner", "_WORD", "_cell_width", "_enable_history",
    "_input_view", "_menu_rows", "_readline_command_completer", "_save_history",
    "_slug", "ChatSession", "add_parser", "build_chat_prompt",
    "choose_slash_completion", "default_project", "find_image_paths",
    "parse_reply", "read_chat_line", "run", "sanitize_command",
    "slash_command_matches", "suggest", "summarize_state",
]


class ChatSession:
    """Interactive chatbot session backed by a read-only lead AI and local slash commands."""

    def __init__(self, project: Optional[Path] = None, lead: Optional[str] = None,
                 input_fn: Callable[[str], str] = input, out: Callable[[str], None] = print,
                 specs: Optional[Dict] = None, health: Optional[Dict] = None,
                 run_cli: Optional[Callable[[List[str]], int]] = None,
                 make_conductor: Optional[Callable] = None, interactive: Optional[bool] = None,
                 office_mode: str = "off"):
        from omnicli import agents as ag
        self.ag = ag
        self.project = Path(project).expanduser().resolve() if project is not None else None
        self.input_fn = input_fn
        self.out = out
        self.specs = specs if specs is not None else ag.load_agent_specs()
        self._health = health
        self.run_cli = run_cli or self._default_run_cli
        self.make_conductor = make_conductor or self._default_conductor
        self.interactive = sys.stdout.isatty() if interactive is None else interactive
        self.history: List[Tuple[str, str]] = []
        self.attachments: Dict[int, str] = {}   # [Image #N] -> stored copy of the image
        self.last_answerer: Optional[str] = None
        self._office_servers = []
        self.office_mode = office_mode
        self.office_url: Optional[str] = None
        self.requested_lead = lead
        self.lead: Optional[str] = None
        self.ready: List[str] = []
        self.down: Dict[str, str] = {}

    @staticmethod
    def _default_run_cli(argv: List[str]) -> int:
        from omnicli import cli
        try:
            return int(cli.main(["--no-banner"] + argv) or 0)
        except SystemExit as ex:
            return int(ex.code or 0) if isinstance(ex.code, int) else 1

    @staticmethod
    def _default_conductor(cfg):
        from omnicli.conductor import Conductor
        return Conductor(cfg)

    def _ask(self, question: str, default_yes: bool = True) -> bool:
        try:
            ans = self.input_fn(c_bold(c_yellow(question + (" [Y/n] " if default_yes else " [y/N] ")))).strip().lower()
        except (EOFError, KeyboardInterrupt):
            self.out("")
            return False
        return ans in ("y", "yes") or (default_yes and ans == "")

    def select_lead(self) -> bool:
        """Select a ready lead agent honoring preferences and cached health."""
        if self._health is None:
            self.out(c_dim("Checking which AIs are ready..."))
            self._health = self.ag.check_health(self.specs)
        order = [n for n in self.ag.PREFERRED_LEAD_ORDER if n in self.specs] + \
                [n for n in self.specs if n not in self.ag.PREFERRED_LEAD_ORDER]
        self.ready = [n for n in order if self._health.get(n, {}).get("ok") and n not in self.down]
        want = self.requested_lead or settings.get("lead")
        if want and want in self.ready:
            self.lead = want
        elif self.ready:
            if want and want not in self.ready:
                self.out(f"{BADGE_WARN} {want} isn't ready ({self._health.get(want, {}).get('reason', 'unknown agent')}); "
                         f"talking to {self.ready[0]} instead.")
            self.lead = self.ready[0]
        else:
            self.lead = None
        return self.lead is not None

    def _workers_block(self) -> str:
        return "\n".join(f"- {w}: {self.specs[w].get('name', w)} - {self.specs[w].get('strengths', '')}"
                         for w in self.ready) or "(none ready)"

    def ask_ai(self, message: str, images: Optional[List[str]] = None) -> Tuple[Optional[str], Optional[Dict]]:
        """Query the lead AI in read-only mode with automatic healthy fallback."""
        images = list(images or [])
        prompt = build_chat_prompt(message, self.history, self.project, self._workers_block(), self.attachments)
        cwd = str(self.project) if self.project is not None and self.project.is_dir() else str(Path.cwd())
        log_dir = paths.omni_home() / "chat" / "logs"
        timeout = float(settings.get("lead_timeout") or 10) * 60
        candidates = [n for n in ([self.lead] + [r for r in self.ready if r != self.lead]) if n and n not in self.down]
        if images:
            capable = [n for n in candidates if self.specs[n].get("sees_images")]
            if not capable:
                self.out(f"{BADGE_WARN} None of the ready AIs can view images; sending only the file path.")
            else:
                if capable[0] != self.lead:
                    self.out(c_dim(f"{self.lead} can't view images headlessly, so {capable[0]} will answer this one."))
                candidates = capable
        for name in candidates:
            if name in self.down:
                continue
            spec = self.ag.with_saved_lead_options(self.specs[name], name)
            if images:
                spec["_images"] = images
            stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
            with _Spinner(f"{name} is thinking...", self.interactive):
                run = self.ag.run_agent(spec, prompt, "readonly", cwd, timeout=timeout,
                                        log_path=log_dir / f"{stamp}-{name}.md",
                                        meta={"kind": "chat", "run_dir": str(self.project or "")})
            if run.ok:
                self.last_answerer = name
                return parse_reply(run.output)
            reason = run.failure_reason()
            self.out(f"{BADGE_WARN} {name} couldn't answer: {reason}")
            if run.auth_problem or getattr(run, "quota_problem", False) or run.error or run.timed_out:
                self.down[name] = reason
                if name == self.lead:
                    self.select_lead()
            nxt = next((c for c in candidates if c not in self.down and c != name
                        and candidates.index(c) > candidates.index(name)), None)
            if nxt:
                self.out(c_dim(f"Asking {nxt} instead..."))
        return None, None

    def take_images(self, line: str) -> Tuple[str, List[str]]:
        """Replace dropped image paths with [Image #N] and retain private copies atomically at 0o600."""
        import tempfile
        hits = find_image_paths(line)
        if not hits:
            return line, []
        store = security.ensure_private_dir(paths.omni_home() / "chat" / "attachments", mode=0o700)
        parts, stored, last = [], [], 0
        for start, end, src in hits:
            n = len(self.attachments) + 1
            src_p = Path(src)
            if src_p.is_symlink():
                self.out(c_yellow(f"Skipped symlinked image path: {src}"))
                parts.append(line[last:end])
                last = end
                continue
            dest = store / f"{datetime.datetime.now():%Y%m%d-%H%M%S}-{n}{src_p.suffix.lower()}"
            if dest.is_symlink():
                self.out(c_yellow(f"Refusing symlinked attachment destination: {dest}"))
                parts.append(line[last:end])
                last = end
                continue
            try:
                src_fd = os.open(str(src_p), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
                with os.fdopen(src_fd, "rb") as s_fh:
                    raw_bytes = s_fh.read()
                fd, tmp_name = tempfile.mkstemp(prefix=".img.", dir=str(store))
                fd_owned = False
                try:
                    os.fchmod(fd, 0o600)
                    fd_owned = True
                    with os.fdopen(fd, "wb") as fh:
                        fh.write(raw_bytes)
                        fh.flush()
                        os.fsync(fh.fileno())
                    os.replace(tmp_name, str(dest))
                except Exception:
                    if not fd_owned:
                        try:
                            os.close(fd)
                        except OSError:
                            pass
                    try:
                        os.unlink(tmp_name)
                    except OSError:
                        pass
                    raise
            except (OSError, security.SecurityError) as ex:
                self.out(c_yellow(f"Could not attach image {src}: {ex}"))
                parts.append(line[last:end])
                last = end
                continue
            self.attachments[n] = str(dest)
            stored.append(str(dest))
            parts += [line[last:start], f"[Image #{n}]"]
            last = end
        parts.append(line[last:])
        text = re.sub(r"[ \t]{2,}", " ", "".join(parts)).strip()
        return text, stored

    def images_in(self, text: str) -> List[str]:
        """Stored paths of every [Image #N] mentioned in text."""
        return [self.attachments[int(n)] for n in dict.fromkeys(_IMAGE_REF_RE.findall(text or ""))
                if int(n) in self.attachments]

    def _redraw_input(self, raw: str, shown: str) -> None:
        if not self.interactive:
            return
        import shutil as _sh
        cols = max(20, _sh.get_terminal_size((100, 20)).columns)
        rows = max(1, -(-(len("you › ") + len(raw)) // cols))
        sys.stdout.write(f"\x1b[{rows}F\x1b[J")
        sys.stdout.flush()
        self.out(c_green(c_bold("you › ")) + shown)

    def run_command(self, argv: List[str]) -> int:
        """Execute a validated `omnicli` subcommand and record in chat history."""
        self.out(c_dim("$ omnicli " + " ".join(shlex.quote(a) for a in argv)))
        rc = self.run_cli(argv)
        self.history.append(("system", f"ran `omnicli {' '.join(argv)}` (exit {rc})"))
        return rc

    def resolve_build_dir(self, dir_hint: str) -> Path:
        """Resolve destination project directory for a proposed team build."""
        home = Path.home().resolve()
        base = home / "omnicli-projects" if Path.cwd().resolve() == home else Path.cwd().resolve()
        hint = (dir_hint or "").strip()
        if not hint:
            return self.project if self.project is not None else (base / "project").resolve()
        p = Path(hint).expanduser()
        if p.is_absolute():
            return p.resolve()
        if self.project is not None and hint.rstrip("/") == self.project.name:
            return self.project
        return (base / p).resolve()

    def start_build(self, goal: str, dir_hint: str = "", images: Optional[List[str]] = None) -> int:
        """Prompt user confirmation and launch a `Conductor` team run."""
        goal = (goal or "").strip()
        if not goal:
            self.out(f"{BADGE_WARN} Tell me what to build, e.g. /build a todo app with FastAPI and tests")
            return 1
        target = self.resolve_build_dir(dir_hint or ("" if self.project is not None else _slug(goal)))
        home = Path(os.path.realpath(str(Path.home())))
        real_target = Path(os.path.realpath(str(target)))
        blocked_targets = {
            home, Path("/"), Path("/etc"), Path("/private/etc"), Path("/System"), Path("/usr"),
            Path("/bin"), Path("/sbin"), Path("/var"), Path("/private/var"),
            paths.omni_home().resolve(), home / ".ssh", home / ".aws", home / ".gnupg", home / ".kube",
        }
        if real_target in blocked_targets or any(
            c in real_target.parents for c in (home / ".ssh", home / ".aws", home / ".gnupg", home / ".kube", paths.omni_home().resolve())
        ):
            self.out(f"{BADGE_FAILED} I won't build directly in sensitive folder {target}. Pick a project folder with /new <dir>.")
            return 1
        state = runs.load_state(target)
        resume = False
        if state:
            phase = state.get("phase", "")
            if phase == "running" and runs.pid_alive(state.get("pid", 0)):
                self.out(f"{BADGE_WARN} A team is already working in {target}. Watch it with /status.")
                return 1
            if phase in ("planned", "stopped", "incomplete", "failed", "running", "planning"):
                self.out(f"{BADGE_INFO} {target.name} has an unfinished run: {c_bold(security.sanitize_terminal_text(str(state.get('goal', ''))[:100]))}")
                if self._ask("Continue that run instead of starting a new one?", default_yes=False):
                    resume = True
        self.out("")
        self.out(f"  {c_bold('Goal:')}   {security.sanitize_terminal_text(goal if not resume else state.get('goal', ''))}")
        self.out(f"  {c_bold('Folder:')} {target}")
        if not self._ask("Start the team?", default_yes=False):
            self.out(c_dim("Okay, not started."))
            return 0
        if state and not resume:
            backup = target / ".omnicli" / "team" / f"state.prev-{datetime.datetime.now():%Y%m%d-%H%M%S}.json"
            try:
                state_src = target / ".omnicli" / "team" / "state.json"
                if not security.has_symlink_component(backup, root=target) and not state_src.is_symlink():
                    state_src.replace(backup)
            except Exception:
                pass
        from omnicli.teamopts import build_team_config
        images = list(dict.fromkeys((images or []) + self.images_in(goal)))
        if images and not resume:
            goal += "\n\nReference images from the user (open these files to look at them):\n" + "\n".join(
                f"- [Image #{n}] {pth}" for n, pth in sorted(self.attachments.items()) if pth in images)
        cfg = build_team_config(argparse.Namespace(), goal="" if resume else goal, project_dir=target, resume=resume)
        if images:
            cfg.images = images
            self.out(c_dim(f"  The team gets {len(images)} reference image(s)."))
        rc = int(self.make_conductor(cfg).run() or 0)
        self.project = target
        after = runs.load_state(target) or {}
        tasks = after.get("tasks") or []
        done = sum(1 for t in tasks if t.get("status") == "done")
        self.history.append(("system", f"the team ran in {target}: phase {after.get('phase', '?')}, "
                                       f"{done}/{len(tasks)} tasks done (exit {rc})"))
        self.out(c_dim(f"\nBack in chat · project {target}"))
        return rc

    def do_action(self, action: Dict, user_request: str = "") -> None:
        """Execute a validated build or read-only command action emitted by the assistant."""
        if action.get("type") == "build":
            goal = str(action.get("goal") or "").strip()
            if user_request and user_request.strip() != goal:
                goal = user_request + ("\n\nBuild brief from the conversation:\n" + goal if goal else "")
            self.start_build(goal, str(action.get("dir") or ""),
                             images=getattr(self, "_current_images", []))
        elif action.get("type") == "command":
            argv, why = sanitize_command(action.get("args") or [], self.project)
            if argv is None:
                self.out(f"{BADGE_WARN} Skipped the suggested command: {why}.")
                return
            if argv[0] in AI_CONFIRM_COMMANDS and not self._ask(
                    f"The AI wants to run `omnicli {' '.join(shlex.quote(a) for a in argv)}`. Run it?", default_yes=False):
                self.out(c_dim("Okay, not run."))
                return
            self.run_command(argv)

    def set_project(self, arg: str, must_exist: bool) -> None:
        """Show or switch the active chat project directory."""
        if not arg:
            self.out(f"Project: {self.project or '(none)'}")
            self.out(c_dim("  " + summarize_state(self.project).replace("\n", "\n  ")))
            return
        p = Path(arg).expanduser()
        p = (p if p.is_absolute() else Path.cwd() / p).resolve()
        if must_exist and not p.is_dir():
            ref = runs.find_run(arg)
            if ref:
                p = Path(ref["dir"])
            else:
                self.out(f"{BADGE_WARN} {p} doesn't exist. Use /new {arg} to start a project there.")
                return
        if p in (Path.home().resolve(), Path("/").resolve()):
            self.out(f"{BADGE_WARN} Pick a project folder, not {p}.")
            return
        self.project = p
        self.out(f"{BADGE_INFO} Project: {c_bold(str(p))}" + ("" if p.exists() else c_dim("  (will be created)")))

    def handle(self, line: str) -> bool:
        """Process one input line. Returns False when the session should end."""
        line = line.strip()
        if not line:
            return True
        if line.startswith("!"):
            cmd = line[1:].strip()
            if cmd:
                cwd = str(self.project) if self.project is not None and self.project.is_dir() else None
                subprocess.run(cmd, shell=True, cwd=cwd)
            return True
        raw = line
        line, images = self.take_images(line)
        self._current_images = images
        if images:
            self._redraw_input(raw, line)
            self.out(c_dim(f"  attached {len(images)} image(s)"))
        if line.startswith("/"):
            return self.slash(line[1:])
        self.history.append(("user", line[:TURN_CHARS]))
        if not self.lead and not self.select_lead():
            self.out(f"{BADGE_FAILED} No AI is ready to chat. Check with /agents or /doctor.")
            return True
        reply, action = self.ask_ai(line, images)
        if reply is None and action is None:
            self.out(c_dim("No answer this time - try again, or use a /command."))
            return True
        if reply:
            safe_reply = security.sanitize_terminal_text(reply, allow_newlines=True)
            self.out(f"{c_magenta(c_bold(self.last_answerer or self.lead or 'omnicli'))} › {safe_reply}")
            self.history.append(("assistant", safe_reply[:TURN_CHARS]))
        if action:
            self.do_action(action, user_request=line)
        return True

    def slash(self, rest: str) -> bool:
        """Handle local or passthrough `/command` invocations."""
        try:
            parts = shlex.split(rest)
        except ValueError:
            parts = rest.split()
        if not parts:
            self.out(HELP)
            return True
        cmd, args = parts[0].lower(), parts[1:]
        if cmd in ("exit", "quit", "q", "bye"):
            return False
        if cmd in ("help", "h", "?"):
            self.out(HELP)
        elif cmd == "clear":
            self.history.clear()
            self.out(c_dim("Conversation cleared."))
        elif cmd in ("project", "cd"):
            self.set_project(" ".join(args), must_exist=True)
        elif cmd == "new":
            if not args:
                self.out(f"{BADGE_WARN} Usage: /new <folder>")
            else:
                self.set_project(" ".join(args), must_exist=False)
        elif cmd in ("lead", "workers", "model", "lead-model", "effort", "lead-effort", "team", "setup"):
            self.team_command(cmd, args)
        elif cmd == "build":
            self.start_build(" ".join(args), images=getattr(self, "_current_images", []))
        elif cmd == "office":
            self.open_office(args)
        elif cmd in PASSTHROUGH:
            argv = [cmd] + args
            if self.project is not None and cmd in DIR_COMMANDS and not ({"-d", "--dir", "--run"} & set(args)):
                argv += ["-d", str(self.project)]
            self.run_command(argv)
        else:
            guess = suggest(cmd, LOCAL_COMMANDS | PASSTHROUGH)
            if guess and self._ask(f"Unknown command /{cmd}. Did you mean /{guess}?"):
                return self.slash(" ".join([guess] + [shlex.quote(a) for a in args]))
            if not guess:
                self.out(f"{BADGE_WARN} Unknown command /{cmd}. Type /help.")
        return True

    def start_live_office(self) -> None:
        """Start the chat's live office web server following `self.project`."""
        from omnicli.commands import office
        try:
            server, url = office.start_preferred(lambda: self.project, fallback=self._office_idle)
        except OSError as ex:
            self.out(f"{BADGE_WARN} The live office could not start ({ex}); chat works as usual.")
            return
        self._office_servers.append(server)
        self.office_url = url
        if self.office_mode == "open":
            self._open_in_browser(url)

    def _office_idle(self, project):
        from omnicli.commands import office
        wanted = settings.get("workers") or []
        workers = [w for w in wanted if w in self.ready] or list(self.ready)
        return office.idle_snapshot(project, self.lead, [w for w in workers if w != self.lead])

    @staticmethod
    def _open_in_browser(url: str) -> bool:
        import webbrowser
        try:
            return bool(webbrowser.open(url))
        except (webbrowser.Error, OSError):
            return False

    def stop_live_office(self) -> None:
        """Shut down all background office HTTP servers started by this session."""
        for server in self._office_servers:
            try:
                server.shutdown()
                server.server_close()
            except Exception:
                pass
        self._office_servers = []
        self.office_url = None

    def open_office(self, args: List[str]) -> None:
        """Open the live team office dashboard for the active or requested run."""
        from omnicli.commands import office

        if not args and self.office_url:
            if self._open_in_browser(self.office_url):
                self.out(f"{BADGE_INFO} Live office opened: {self.office_url}  (chat remains available here)")
            else:
                self.out(f"{BADGE_INFO} Live office: {self.office_url}  - open that link in your browser.")
            return
        if len(args) > 1:
            self.out(f"{BADGE_WARN} Usage: /office [run number, project path, or name]")
            return
        ref, dir_opt = (args[0], None) if args else (None, None)
        if ref:
            candidate = Path(ref).expanduser()
            if candidate.is_dir():
                ref, dir_opt = None, str(candidate)
        elif self.project is not None:
            dir_opt = str(self.project)
        project_dir, problem = office.status.resolve_run(ref, dir_opt, cwd=str(self.project or Path.cwd()))
        if project_dir is None:
            self.out(f"{BADGE_WARN} {problem}")
            return
        try:
            server, url = office.start_background(project_dir)
        except OSError as ex:
            self.out(f"{BADGE_WARN} Could not open the office view: {ex}")
            return
        self._office_servers.append(server)
        import webbrowser
        try:
            opened = webbrowser.open(url)
        except (webbrowser.Error, OSError):
            opened = False
        if opened:
            self.out(f"{BADGE_INFO} Live office opened: {url}  (chat remains available here)")
        else:
            self.out(f"{BADGE_INFO} Live office is running at {url}; open that link in your browser.  "
                     "(chat remains available here)")

    def team_command(self, cmd: str, args: List[str]) -> None:
        """Dispatch `/team`, `/setup`, `/lead`, `/workers`, `/model`, and `/effort` commands."""
        from omnicli.commands import models_cmd as mc
        from omnicli.picker import CANCEL, choose_one
        if self.lead is None or not self.ready:
            self.select_lead()
        ready = self.ready
        if cmd == "team":
            if args:
                action = args[0].lower()
                if action in ("custom", "configure") and len(args) == 1:
                    mc.run_custom_team(self.specs, ready, self._health or {},
                                       input_fn=self.input_fn, out=self.out)
                    self.requested_lead = None
                    self.select_lead()
                    return
                if action == "save" and len(args) == 2:
                    from omnicli import profiles
                    try:
                        profiles.save(args[1])
                    except profiles.ProfileError as ex:
                        self.out(f"{BADGE_WARN} Could not save team: {ex}")
                        return
                    self.out(f"{BADGE_INFO} Saved team '{args[1]}' with its lead, workers, and per-CLI models.")
                    return
                if action == "use" and len(args) == 2:
                    from omnicli import profiles
                    try:
                        profiles.apply(args[1])
                    except profiles.ProfileError as ex:
                        self.out(f"{BADGE_WARN} Could not load team: {ex}")
                        return
                    self.requested_lead = None
                    self.select_lead()
                    self.out(f"{BADGE_INFO} Loaded team '{args[1]}'.")
                    return
                if action == "list" and len(args) == 1:
                    from omnicli import profiles
                    try:
                        names = sorted(profiles.load_all())
                    except profiles.ProfileError as ex:
                        self.out(f"{BADGE_WARN} Could not list teams: {ex}")
                        return
                    if not names:
                        self.out(c_dim("No saved teams yet. Use /team save <name>."))
                    else:
                        self.out("Saved teams: " + ", ".join(names))
                    return
                self.out(f"{BADGE_WARN} Usage: /team [custom | save <name> | use <name> | list]")
                return
            for line in mc.describe_team(self.specs, ready, self._health or {}):
                self.out("  " + line)
            self.out(c_dim(f"  You're talking to {self.lead or '(no AI ready)'} in this chat."))
            return
        if cmd == "setup":
            mc.run_setup(self.specs, ready, self._health or {}, input_fn=self.input_fn, out=self.out)
            self.requested_lead = None
            self.select_lead()
            return
        if cmd == "lead":
            if args:
                if args[0] not in ready:
                    self.out(f"{BADGE_WARN} {args[0]} isn't ready. Ready: {', '.join(ready) or 'none'}")
                    return
                from omnicli import settings as st
                st.set_value("lead", args[0])
                choice = args[0]
                self.out(f"  lead = {args[0]} (saved)")
            else:
                choice = mc.pick_lead(self.specs, ready, self.input_fn, self.out)
            if isinstance(choice, str):
                self.requested_lead = choice
                self.select_lead()
                self.out(f"Now talking to {c_bold(self.lead)} - it will also lead team builds.")
            return
        if cmd == "workers":
            mc.pick_workers(self.specs, ready, self.input_fn, self.out)
            return
        name = args[0] if args else None
        if name is None:
            key = "model_args" if cmd in ("model", "lead-model") else "effort_args"
            candidates = [(n, self.specs[n].get("name", n)) for n in ready if self.specs[n].get(key)]
            if not candidates:
                self.out(f"{BADGE_WARN} No ready AI supports choosing a {cmd}.")
                return
            role = "lead" if cmd in ("lead-model", "lead-effort") else "worker"
            name = choose_one(f"Which AI's {role} model do you want to change?" if cmd in ("model", "lead-model")
                              else f"Which AI's {role} effort do you want to change?" if cmd in ("effort", "lead-effort")
                              else f"Which AI's {cmd} do you want to change?", candidates, current=self.lead,
                              input_fn=self.input_fn, out=self.out)
            if name is CANCEL:
                return
            name = name or self.lead
        if name not in self.specs:
            self.out(f"{BADGE_WARN} Unknown AI '{name}'. Known: {', '.join(self.specs)}")
            return
        if cmd in ("model", "lead-model"):
            is_lead_model = cmd == "lead-model"
            choice = mc.pick_model(name, self.specs[name], self.input_fn, self.out,
                                   setting_key="lead_models" if is_lead_model else "models",
                                   role_label="lead planning and review" if is_lead_model else "worker tasks",
                                   inherit_worker=is_lead_model)
            if isinstance(choice, str) and name != self.lead:
                self.out(f"  Chat is still with {self.lead}; use /lead {name} to switch.")
        else:
            lead_effort = cmd == "lead-effort"
            mc.pick_effort(name, self.specs[name], self.input_fn, self.out,
                           setting_key="lead_effort" if lead_effort else "effort",
                           role_label="lead planning and review" if lead_effort else "worker tasks")

    def welcome(self) -> None:
        """Print startup banner showing active lead, project, and office URL."""
        state_line = ""
        if self.project is not None:
            st = runs.load_state(self.project)
            if st:
                tasks = st.get("tasks") or []
                done = sum(1 for t in tasks if t.get("status") == "done")
                state_line = c_dim(f"  ({st.get('phase', '?')}, {done}/{len(tasks)} tasks)")
        self.out(f"{c_bold('OmniCLI chat')} · talking to {c_magenta(self.lead or '(no AI ready)')} · "
                 f"project {c_cyan(str(self.project) if self.project else '(none yet)')}{state_line}")
        self.out(c_dim("Type what you want in plain English, e.g. \"build a todo app with FastAPI and tests\" "
                       "or \"why did t2 fail?\""))
        if self.office_url:
            self.out(f"{c_bold('Live office')} {c_cyan(self.office_url)}  "
                     + c_dim("watch your AI team work in the browser · /office opens it"))
        self.out(c_dim("Type / for command suggestions · arrow keys choose · !cmd runs a shell command · /exit or Ctrl-D to quit\n"))

    def loop(self) -> int:
        """Run the interactive chat REPL until EOF or `/exit`."""
        _enable_history()
        self.select_lead()
        if self.office_mode in ("on", "open"):
            self.start_live_office()
        self.welcome()
        while True:
            try:
                prompt = c_green(c_bold("you › "))
                if self.interactive and self.input_fn is input:
                    line = read_chat_line(prompt)
                else:
                    line = self.input_fn(prompt)
            except EOFError:
                self.out("")
                break
            except KeyboardInterrupt:
                self.out(c_dim("\n(Ctrl-C) - type /exit or press Ctrl-D to quit"))
                continue
            try:
                if not self.handle(line):
                    break
            except KeyboardInterrupt:
                self.out(c_dim("\nInterrupted - back in chat."))
        self.stop_live_office()
        self.out(c_dim("Bye!"))
        return 0


def add_parser(subparsers) -> None:
    """Register the `chat` CLI subparser."""
    p = subparsers.add_parser("chat", help="Talk to OmniCLI like a chatbot (also: just run `omnicli`)")
    p.add_argument("-d", "--dir", help="Project folder (default: the current folder unless it's your home)")
    p.add_argument("--lead", help="Which AI to talk to (default: your `lead` setting, else the best ready one)")
    p.add_argument("--no-office", action="store_true",
                   help="Don't start the live office view (default: the `office` setting, normally on)")
    p.set_defaults(func=run)


def run(args) -> int:
    """CLI handler for `omnicli chat`."""
    project = None
    if getattr(args, "dir", None):
        project = Path(args.dir).expanduser().resolve()
    else:
        project = default_project()
    mode = "off" if getattr(args, "no_office", False) else str(settings.get("office") or "on").lower()
    if mode not in ("on", "open", "off"):
        mode = "on"
    return ChatSession(project=project, lead=getattr(args, "lead", None), office_mode=mode).loop()
