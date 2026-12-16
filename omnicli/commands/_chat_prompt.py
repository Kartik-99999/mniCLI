"""Prompt formatting, image path extraction, and command sanitization for `omnicli chat`."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from omnicli import runs

HISTORY_TURNS = 8          # conversation turns sent to the AI each message
TURN_CHARS = 1500          # each remembered turn is trimmed to this
ACTION_RE = re.compile(r"^\s*[`*_]*ACTION[`*_]*\s*:[`*_]*\s*[`*_]*(\{.*\})[`*_]*\s*$", re.I)

_WORD = r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}"
AI_COMMAND_SCHEMA = {
    "status":   ({"--json": None}, 1),
    "runs":     ({"--all": None, "--json": None}, 0),
    "usage":    ({"--days": r"\d{1,4}", "--since": r"\d{4}-\d{2}-\d{2}", "--by": r"agent|kind|run|day",
                  "--agent": _WORD, "--json": None}, 0),
    "logs":     ({"--agent": _WORD, "--lead": None, "--prompt": None, "--stderr": None, "--list": None,
                  "--tail": r"\d{1,5}", "--json": None}, 1),
    "export":   ({"--format": r"md|json|html"}, 1),
    "doctor":   ({"--json": None}, 0),
    "agents":   ({}, 0),
    "config":   ({}, 2),
    "undo":     ({"--list": None, "--json": None}, 1),
    "rewind":   ({"--list": None, "--json": None}, 1),
    "continue": ({}, 0),
    "resume":   ({}, 1),
    "review":   ({"--json": None, "--lead": _WORD}, 40),
}
AI_ALLOWED_COMMANDS = set(AI_COMMAND_SCHEMA)
AI_CONFIG_SUBCOMMANDS = {"list", "get", "path", None}
# AI-proposed commands that change files or spend AI quota: always ask the user first.
AI_CONFIRM_COMMANDS = {"export", "undo", "rewind", "continue", "resume", "review"}
# Commands that take -d DIR; chat fills in the current project automatically.
DIR_COMMANDS = {"status", "logs", "export", "undo", "rewind", "review", "usage"}
# Slash commands passed straight through to the matching `omnicli <command>`.
PASSTHROUGH = {"status", "runs", "usage", "logs", "undo", "rewind", "export", "review", "doctor",
               "agents", "config", "continue", "resume", "init", "models"}
LOCAL_COMMANDS = {"help", "exit", "quit", "clear", "project", "new", "build", "lead", "workers", "model",
                  "lead-model", "effort", "lead-effort", "team", "setup", "office"}

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".tif", ".tiff", ".heic"}
_PATH_RE = re.compile(r"""'([^'\n]+)'|"([^"\n]+)"|((?:~|/)(?:\\.|[^\s\\'"])+)""")
_IMAGE_REF_RE = re.compile(r"\[Image #(\d+)\]")

HELP = """\
Talk in plain English - the lead AI answers, and asks before the team builds anything.
  build a todo app with FastAPI and SQLite      why did t2 fail?      add tests for the API

/build <goal>        start the team now (no AI call to decide)
/status  /runs  /logs [task]  /usage  /export  /undo <task>  /continue  /review  /doctor  /agents  /config
/project [dir]       show or switch the project folder (/new <dir> for a folder that doesn't exist yet)
/team                show the active team; /team custom builds a lineup
/team save|use|list  save, restore, or list named team lineups and per-CLI models
/lead [agent]        choose the lead AI (plans, reviews, and is who you talk to here)
/workers             choose which AIs work on tasks
/model [agent]       set worker model       /lead-model [agent] set lead model separately
/effort [agent]      set worker reasoning effort
/lead-effort [agent] set lead reasoning effort separately
/office [run|path]   open the live team office in your browser (chat starts it for you)
/models              list every AI's available models           /setup           guided setup of all of it
/clear               forget the conversation so far
!<command>           run a shell command in the project folder, e.g. !ls  !git log --oneline
/exit                quit (or Ctrl-D)
Type / to open the command menu; use ↑/↓ to choose and Enter to select."""


def find_image_paths(line: str) -> List[Tuple[int, int, str]]:
    """(start, end, real path) for every existing non-symlink image file path in typed/dropped text."""
    found = []
    for m in _PATH_RE.finditer(line):
        raw = m.group(1) or m.group(2)
        cand = raw if raw is not None else re.sub(r"\\(.)", r"\1", m.group(3))
        p = Path(cand).expanduser()
        try:
            if p.suffix.lower() in IMAGE_EXTS and not p.is_symlink() and p.is_file():
                found.append((m.start(), m.end(), str(p.resolve())))
        except OSError:
            continue
    return found


def suggest(word: str, choices) -> Optional[str]:
    """Closest known command for a typo (e.g. 'ussage' -> 'usage'), or None."""
    import difflib
    hits = difflib.get_close_matches(word.lower(), sorted(choices), n=1, cutoff=0.7)
    return hits[0] if hits else None


def parse_reply(text: str) -> Tuple[str, Optional[Dict]]:
    """Split the AI's answer into (visible reply, action or None)."""
    lines = (text or "").strip().splitlines()
    action, keep = None, []
    for line in lines:
        m = ACTION_RE.match(line)
        if m:
            try:
                obj = json.loads(m.group(1))
                if isinstance(obj, dict) and obj.get("type") in ("build", "command"):
                    action = obj
                    continue
            except ValueError:
                pass
        keep.append(line)
    reply = "\n".join(keep).strip()
    reply = re.sub(r"\n?```\s*$", "", reply).strip() if reply.endswith("```") and reply.count("```") % 2 else reply
    return reply, action


def sanitize_command(args: List[str], project: Optional[Path]) -> Tuple[Optional[List[str]], str]:
    """Validate an AI-proposed command against AI_COMMAND_SCHEMA. Returns (argv or None, reason if refused)."""
    if not args or not isinstance(args, list):
        return None, "empty command"
    args = [str(a) for a in args if str(a).strip()]
    if args and args[0] == "omnicli":
        args = args[1:]
    if not args or args[0] not in AI_COMMAND_SCHEMA:
        return None, f"'{args[0] if args else ''}' isn't something I can run from chat"
    cmd, rest = args[0], args[1:]
    flags, max_pos = AI_COMMAND_SCHEMA[cmd]
    positionals: List[str] = []
    i = 0
    while i < len(rest):
        tok = rest[i]
        if tok.startswith("-"):
            if tok not in flags:
                return None, f"the option '{tok}' isn't allowed from chat - type the command yourself if you want it"
            rule = flags[tok]
            if rule is not None:
                if i + 1 >= len(rest) or not re.fullmatch(rule, rest[i + 1]):
                    return None, f"'{tok}' needs a valid value"
                i += 1
        else:
            positionals.append(tok)
        i += 1
    if len(positionals) > max_pos:
        return None, f"too many arguments for '{cmd}'"
    if cmd == "config":
        sub = positionals[0] if positionals else None
        if sub not in AI_CONFIG_SUBCOMMANDS or (sub != "get" and len(positionals) > 1):
            return None, "changing settings needs you to type /config set ... yourself"
    if project is not None and cmd in DIR_COMMANDS:
        args = args + ["-d", str(project)]
    return args, ""


def summarize_state(project: Optional[Path]) -> str:
    """Summarize active run state concisely for chat prompts and `/project`."""
    if project is None:
        return "No project folder selected yet."
    state = runs.load_state(project)
    if not state:
        return f"{project} has no OmniCLI team run yet."
    tasks = state.get("tasks") or []
    done = sum(1 for t in tasks if t.get("status") == "done")
    lines = [f"Team run goal: {state.get('goal', '')}",
             f"Phase: {state.get('phase', '?')} · {done}/{len(tasks)} tasks done · lead {state.get('lead', '?')}"]
    for t in tasks[:20]:
        note = (t.get("review_note") or "").strip()
        lines.append(f"- {t.get('id')} [{t.get('status')}] ({t.get('agent_used') or t.get('assignee')}) "
                     f"{t.get('title', '')}" + (f" - {note[:120]}" if note else ""))
    final = state.get("final") or {}
    if final.get("summary"):
        lines.append(f"Lead's final summary: {str(final['summary'])[:600]}")
    for issue in (final.get("remaining_issues") or [])[:5]:
        lines.append(f"Remaining issue: {str(issue)[:200]}")
    return "\n".join(lines)


def build_chat_prompt(message: str, history: List[Tuple[str, str]], project: Optional[Path],
                      workers_block: str, attachments: Optional[Dict[int, str]] = None) -> str:
    """Build the read-only chat assistant prompt including state, tree, and action schema."""
    from omnicli.conductor import list_tree

    convo = "\n".join(f"{'User' if role == 'user' else 'You' if role == 'assistant' else 'OmniCLI'}: {text}"
                      for role, text in history[-HISTORY_TURNS * 2:]) or "(this is the first message)"
    tree = list_tree(project, max_entries=80) if project is not None and project.is_dir() else "(no folder)"
    images = ""
    if attachments:
        images = ("\nIMAGES THE USER ATTACHED (open the file to look at it; refer to them as [Image #N]):\n"
                  + "\n".join(f"[Image #{n}] = {path}" for n, path in sorted(attachments.items())) + "\n"
                  + "When a build should follow an image, mention it as [Image #N] in the goal - OmniCLI passes "
                    "the image to the team.\n")
    return f"""[OmniCLI chat]
You are OmniCLI's assistant, chatting with the user in their terminal. OmniCLI runs a TEAM of AI
coding CLIs (listed below) that can build and change code. You yourself are READ-ONLY: never create,
edit or delete files and never run commands that change anything. You may read files in the project
folder to answer questions.

CURRENT PROJECT FOLDER: {project or "(none - ask what to build or where)"}
{summarize_state(project)}

FILES:
{tree}

TEAM (AI CLIs that are ready):
{workers_block}
{images}
WHAT YOU CAN DO
1. Answer and discuss. For a research request, investigate the relevant project files and accessible primary
   sources. Cite the file or document supporting important claims. Say which details are inferred or unverified.
   For a quick factual question, answer directly.
2. Start the team building - when the user asks to create, build, add, change or fix code, reply with
   one short sentence about what you'll have the team do, then on the LAST line:
   ACTION: {{"type": "build", "goal": "<precise, self-contained goal: what to build or change, language/framework, tests>", "dir": "<folder, or empty to use the current project>"}}
   For a change to an existing project, write the goal as a change ("In the existing todo app, add ...").
   For a brand-new project with no current folder, suggest a short folder name in "dir" (e.g. "todo-app").
3. Run an OmniCLI command for them - last line:
   ACTION: {{"type": "command", "args": ["status"]}}
   Allowed (no other options): status, runs [--all], usage [--by agent|kind|run|day] [--days N],
   logs [TASK] [--tail N], export [--format md|json|html], doctor, agents, config list|get KEY,
   undo TASK, continue, resume [REF], review [focus text]. The user confirms undo/continue/resume/review.
Use at most ONE ACTION line, only when the user clearly wants that. Otherwise just answer.

CONVERSATION SO FAR:
{convo}

User: {message}
"""


def _slug(text: str) -> str:
    stop = {"a", "an", "the", "with", "and", "for", "to", "of", "in", "on", "build", "create", "make", "me",
            "please", "app", "using"}
    words = [w for w in re.findall(r"[a-z0-9]+", text.lower()) if w not in stop][:4]
    return "-".join(words) or "project"


def default_project(cwd: Optional[Path] = None) -> Optional[Path]:
    """The folder you launched from - unless that's your home or / (then: none yet)."""
    cwd = (cwd or Path.cwd()).resolve()
    if cwd in (Path.home().resolve(), Path("/").resolve()):
        return None
    return cwd
