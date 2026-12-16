"""Task models, scope validation, tool probing, and plan-editing helpers for Team Conductor."""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
from dataclasses import dataclass, field, fields
from pathlib import Path, PurePosixPath
from typing import Callable, Dict, List, Optional, Tuple

from omnicli import ledger, security

IGNORE_DIRS = {
    ".git", ".omnicli", "node_modules", ".venv", "venv", "__pycache__", ".pytest_cache",
    ".mypy_cache", ".ruff_cache", ".next", "dist", "build", "target", ".idea", ".vscode",
}
# Kept out of checkpoints via .git/info/exclude (local only; the project's .gitignore is untouched).
GIT_EXCLUDES = [
    ".omnicli/", "node_modules/", ".venv/", "venv/", "__pycache__/", "*.pyc",
    ".pytest_cache/", ".mypy_cache/", ".ruff_cache/", ".next/", ".DS_Store",
    # never let a checkpoint commit secrets that happen to sit in the project folder
    ".env", ".env.*", ".envrc", "!.env.example", "!.env.sample", "!.env.template",
    "*.pem", "*.key", "*.p12", "*.pfx", "*.keystore", "*.jks", "id_rsa*", "id_ecdsa*", "id_ed25519*",
    ".ssh/", ".aws/", ".gcp/", ".kube/", ".npmrc", ".pypirc", ".netrc",
    "credentials.json", "credentials.*", "*secret*.json", "secrets.*", "service-account*.json",
    "*.tfstate", "*.tfstate.*",
]
PROBE_TOOLS = [
    "python3", "pip3", "pytest", "node", "npm", "npx", "pnpm", "yarn", "bun", "deno",
    "go", "cargo", "java", "mvn", "gradle", "make", "docker", "ruby", "php", "swift",
    "chromium", "google-chrome", "firefox",
]
SUMMARY_MARKER = "=== SUMMARY ==="
MAX_DIFF_CHARS = 14000
PY_MODULES = ["pytest"]

_GENERATED_DIRS = {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", "node_modules", ".tox"}
_GENERATED_FILES = {".DS_Store", ".coverage"}


@dataclass
class Task:
    """Single unit of work assigned by the lead engineer."""

    id: str
    title: str
    assignee: str
    instructions: str
    depends_on: List[str] = field(default_factory=list)
    owns: List[str] = field(default_factory=list)
    acceptance: str = ""
    verify: str = ""
    verify_note: str = ""   # why a planned verify command was refused (shown to the user)
    category: str = "other"
    round: int = 1
    status: str = "pending"  # pending | running | done | failed | skipped
    agent_used: str = ""
    summary: str = ""
    review_note: str = ""
    attempts: List[Dict] = field(default_factory=list)
    commit: str = ""
    duration_sec: float = 0.0
    workspace: str = ""
    outcome_recorded: bool = False
    # Behaviors observed before or during this task that each subsequent revision must retain.
    passing_workflow_checks: Optional[List[str]] = None

    @classmethod
    def from_dict(cls, d: Dict) -> "Task":
        """Construct a Task from persisted state, ignoring unknown keys."""
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in d.items() if k in known})


@dataclass
class TeamConfig:
    """Configuration for a multi-agent Conductor session."""

    goal: str
    project_dir: Path
    lead: Optional[str] = None
    workers: Optional[List[str]] = None
    jobs: int = 2
    max_rounds: int = 2
    retries: int = 1
    task_timeout_min: float = 25
    lead_timeout_min: float = 10
    max_tasks: int = 10
    review: bool = True
    use_git: bool = True
    auto_approve: bool = False
    approve_tasks: bool = False
    notify: bool = False
    use_worktrees: bool = False
    cross_vendor_review: bool = False
    red_team: bool = False
    human_worker: bool = False
    plan_only: bool = False
    resume: bool = False
    confirm_saved_plan: bool = False
    recheck: bool = False
    models: Dict[str, str] = field(default_factory=dict)
    lead_models: Dict[str, str] = field(default_factory=dict)
    effort: Dict[str, str] = field(default_factory=dict)
    lead_effort: Dict[str, str] = field(default_factory=dict)
    max_calls: int = 0
    max_minutes: float = 0.0
    stream_output: bool = True
    add_dirs: List[str] = field(default_factory=list)
    project_name: Optional[str] = None
    images: List[str] = field(default_factory=list)


def _norm_path(p: str) -> Optional[str]:
    p = str(p).strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    p = p.rstrip("/")
    if p.startswith("/") or p.startswith("~") or ".." in PurePosixPath(p).parts:
        return None  # never let a plan claim paths outside the project
    # a glob only claims its fixed prefix ("src/*.py" -> "src")
    parts = []
    for part in PurePosixPath(p).parts if p not in ("", ".") else ():
        if any(ch in part for ch in "*?["):
            break
        parts.append(part)
    if parts and parts[0] in {".git", ".omnicli"}:
        return None
    return "/".join(parts)


def paths_overlap(a: List[str], b: List[str]) -> bool:
    """True if any path in a is equal to / inside / a parent of any path in b. '' means 'everything'."""
    for x in a:
        px = PurePosixPath(x).parts if x else ()
        for y in b:
            py = PurePosixPath(y).parts if y else ()
            n = min(len(px), len(py))
            if px[:n] == py[:n]:
                return True
    return False


def protected_scope_conflicts(tasks: List[Task], protected_paths: List[str]) -> List[str]:
    """Find planned tasks that could overwrite files already being edited outside this run."""
    if not protected_paths:
        return []
    issues = []
    for task in tasks:
        if not task.owns:
            issues.append("{} has whole-project scope (owns is empty) while other work is active".format(task.id))
            continue
        conflicts = [path for path in protected_paths if paths_overlap(task.owns, [path])]
        if conflicts:
            issues.append("{} owns protected path(s): {}".format(task.id, ", ".join(conflicts[:8])))
    return issues


def classify_task(text: str) -> str:
    """Infer a coarse skill category from task text and owned paths."""
    value = str(text or "").lower()
    checks = (
        ("tests", ("test", "pytest", "unittest", "spec")),
        ("docs", ("readme", "documentation", "docs", "tutorial", "changelog")),
        ("design", ("design", "mockup", "screenshot", "visual", "ui polish")),
        ("frontend", ("frontend", "front-end", "react", "vue", "css", "html", "component", "page", "ui")),
        ("backend", ("backend", "back-end", "api", "endpoint", "database", "sql", "auth", "server")),
        ("devops", ("deploy", "docker", "ci/cd", "pipeline", "infrastructure", "workflow", "release")),
    )
    for category, words in checks:
        if any(word in value for word in words):
            return category
    return "other"


def file_in_scope(path: str, owns: List[str]) -> bool:
    """True when `path` overlaps any declared owned path."""
    return paths_overlap([path], owns)


def is_generated_path(path: str) -> bool:
    """True for build/test by-product paths that should not count as source changes."""
    parts = path.split("/")
    return (any(part in _GENERATED_DIRS or part.endswith(".egg-info") for part in parts[:-1])
            or parts[-1] in _GENERATED_FILES or parts[-1].endswith((".pyc", ".pyo")))


def normalize_tasks(
    raw_tasks: List, workers: List[str], existing_ids: Optional[List[str]] = None,
    prefix: str = "t", max_tasks: int = 10, round_no: int = 1,
) -> List[Task]:
    """Turn the lead's JSON into valid Tasks: unique ids, real workers, known deps, no cycles."""
    existing = set(existing_ids or [])
    tasks: List[Task] = []
    seen = set(existing)
    rr = 0
    for i, raw in enumerate([r for r in raw_tasks if isinstance(r, dict)][:max_tasks], start=1):
        # ids come from the AI lead and end up in log file names and commit messages:
        # keep them to safe characters so an id like "../x" can't escape the logs folder
        tid = re.sub(r"[^A-Za-z0-9_.-]+", "-", str(raw.get("id") or "").strip()).strip(".-")[:40] or f"{prefix}{i}"
        base, n = tid, 2
        while tid in seen:
            tid, n = f"{base}-{n}", n + 1
        seen.add(tid)
        assignee = str(raw.get("assignee") or raw.get("worker") or "").strip().lower()
        if assignee in ("me", "human") and "human" in workers:
            assignee = "human"
        if assignee not in workers:
            assignee = workers[rr % len(workers)]
            rr += 1
        owns_raw = raw.get("owns") or raw.get("files") or []
        if isinstance(owns_raw, str):
            owns_raw = [owns_raw]
        owns = []
        for p in owns_raw:
            np_ = _norm_path(p)
            if np_ is not None and np_ not in owns:
                owns.append(np_)
        deps = raw.get("depends_on") or raw.get("after") or []
        if isinstance(deps, str):
            deps = [deps]
        title = str(raw.get("title") or raw.get("name") or tid).strip()
        tasks.append(Task(
            id=tid,
            title=title,
            assignee=assignee,
            instructions=str(raw.get("instructions") or raw.get("description") or title).strip(),
            depends_on=[str(d) for d in deps],
            owns=owns,
            acceptance=str(raw.get("acceptance") or raw.get("acceptance_criteria") or "").strip(),
            verify=str(raw.get("verify") or "").strip(),
            verify_note="",
            category=(str(raw.get("category") or "").strip().lower()
                      if str(raw.get("category") or "").strip().lower() in ledger.SKILL_CATEGORIES
                      else classify_task(" ".join((title, str(raw.get("instructions") or raw.get("description") or ""),
                                                   " ".join(owns))))),
            round=round_no,
        ))

    ids = {t.id for t in tasks} | existing
    for t in tasks:
        t.depends_on = [d for d in dict.fromkeys(t.depends_on) if d in ids and d != t.id]

    # break dependency cycles inside this batch
    batch = {t.id: t for t in tasks}
    resolved = set(existing)
    remaining = list(tasks)
    while remaining:
        ready = [t for t in remaining if all(d in resolved or d not in batch for d in t.depends_on)]
        if not ready:
            victim = remaining[0]
            victim.depends_on = [d for d in victim.depends_on if d in resolved or d not in batch]
            continue
        for t in ready:
            resolved.add(t.id)
            remaining.remove(t)

    # verify commands run on the user's machine: drop any that aren't plain test invocations
    from omnicli import settings as _settings
    from omnicli.safecmd import verify_allowed
    policy = _settings.get("verify_policy")
    for t in tasks:
        if t.verify:
            ok, why = verify_allowed(t.verify, policy)
            if not ok:
                t.verify_note = f"`{t.verify}` {why}"
                t.verify = ""
    return tasks


def extract_summary(output: str, limit: int = 3000) -> str:
    """Return the worker's trailing summary section or final lines."""
    text = output or ""
    if SUMMARY_MARKER in text:
        text = text.rsplit(SUMMARY_MARKER, 1)[1]
    else:
        text = "\n".join(text.strip().splitlines()[-40:])
    text = text.strip()
    return text[-limit:] if len(text) > limit else text


def list_tree(root: Path, max_entries: int = 150, max_depth: int = 4) -> str:
    """Format a bounded project directory listing excluding generated/ignored dirs."""
    lines: List[str] = []

    def walk(d: Path, depth: int):
        if len(lines) >= max_entries or depth > max_depth:
            return
        try:
            entries = sorted(d.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
        except Exception:
            return
        for p in entries:
            if len(lines) >= max_entries:
                lines.append("  ... (truncated)")
                return
            if p.name in IGNORE_DIRS or p.name == ".DS_Store" or p.is_symlink():
                continue
            rel = p.relative_to(root).as_posix()
            lines.append(rel + ("/" if p.is_dir() else ""))
            if p.is_dir():
                walk(p, depth + 1)

    walk(root, 1)
    return "\n".join(lines) if lines else "(empty directory)"


def tool_report() -> Tuple[List[str], List[str]]:
    """(installed, missing) dev tools, including python modules people often assume exist (pytest)."""
    have = [t for t in PROBE_TOOLS if shutil.which(t)]
    missing = [t for t in PROBE_TOOLS if t not in have]
    py = shutil.which("python3")
    for mod in PY_MODULES:
        ok = bool(py) and subprocess.run(
            [py, "-c", f"import {mod}"],
            env=security.filtered_env(allow_fake_env=False),
            stdin=subprocess.DEVNULL,
            capture_output=True,
        ).returncode == 0
        (have if ok else missing).append(f"python3 -m {mod}")
    return have, missing


def available_tools() -> List[str]:
    """Return list of detected installed dev tools."""
    return tool_report()[0]


def missing_dependency(code: int, out: str, project_dir: Path) -> str:
    """Explain a verify failure caused by the machine (tool/module not installed) rather than by the code."""
    if code == 0 or not out:
        return ""
    if "sandbox-exec: sandbox_apply: Operation not permitted" in out:
        return "macOS sandbox could not launch the verification command"
    m = re.search(r"No module named '?([A-Za-z0-9_.]+)'?", out)
    if m:
        root = m.group(1).split(".")[0]
        if "Traceback" not in out and not any((project_dir / c).exists() for c in (root, root + ".py", "src/" + root)):
            return f"python module '{root}' is not installed on this machine"
    m = re.search(r"(?:^|\s)([\w.\-/]+): (?:command )?not found", out)
    if code == 127 and m:
        cmd = m.group(1)
        if not cmd.startswith((".", "/")) and not (project_dir / cmd).exists():
            return f"command '{cmd}' is not installed on this machine"
    return ""


def verify_passed(verify: Optional[Tuple[int, str, str]]) -> bool:
    """None (no check) or exit 0 pass. Missing external tools pass only if not a sandbox block."""
    if verify is None or verify[0] == 0:
        return True
    reason = (verify[2] or "").lower()
    if not reason or "sandbox" in reason:
        return False
    return True


def parse_agent_values(items: Optional[List[str]], flag: str = "--model", what: str = "VALUE") -> Dict[str, str]:
    """['claude=opus', 'codex=o3'] -> {'claude': 'opus', 'codex': 'o3'}; ValueError with a friendly message."""
    out: Dict[str, str] = {}
    for raw in items or []:
        agent, sep, value = str(raw).partition("=")
        agent, value = agent.strip(), value.strip()
        if not sep or not agent or not value or any(ch.isspace() for ch in agent):
            raise ValueError(f"{flag} expects AGENT={what} (e.g. {flag} claude={'opus' if what == 'MODEL' else 'high'}); "
                             f"got '{raw}'")
        out[agent] = value
    return out


def resolve_add_dirs(dirs: Optional[List[str]]) -> List[str]:
    """Absolute, existing, de-duplicated directories; ValueError for missing/sensitive dirs."""
    home = Path(os.path.realpath(str(Path.home())))
    from omnicli import paths as _paths
    sensitive = {
        Path("/"), Path("/etc"), Path("/private/etc"), Path("/System"), Path("/usr"),
        Path("/bin"), Path("/sbin"), Path("/var"), Path("/private/var"),
        home, _paths.omni_home().resolve(),
        home / ".ssh", home / ".aws", home / ".gnupg", home / ".kube", home / ".docker",
        home / ".config", home / ".claude", home / ".codex",
    }
    out: List[str] = []
    for raw in dirs or []:
        p = Path(os.path.realpath(str(Path(str(raw)).expanduser())))
        if p == Path(p.anchor) or p in sensitive or p in home.parents:
            raise ValueError(f"--add-dir {raw}: refusing sensitive system or credential directory ({p}). "
                             "Point it at a specific project directory.")
        for cred_dir in (
            home / ".ssh",
            home / ".aws",
            home / ".gnupg",
            home / ".kube",
            home / ".docker",
            home / ".config",
            home / ".claude",
            home / ".codex",
            _paths.omni_home().resolve(),
        ):
            if cred_dir in p.parents:
                raise ValueError(f"--add-dir {raw}: refusing credential subdirectory ({p}).")
        if not p.is_dir():
            raise ValueError(f"--add-dir {raw}: {p} is not an existing directory")
        if str(p) not in out:
            out.append(str(p))
    return out


def enforce_completion_gate(data: Dict, tasks: List[Task],
                            checks: List[Tuple[str, Tuple[int, str, str]]]) -> Dict:
    """Do not report a complete project when a task or runnable required check failed."""
    result = dict(data or {})
    issues = []
    if not tasks:
        issues.append("No tasks exist in this run.")
    unfinished = [f"{t.id} ({t.status})" for t in tasks if t.status != "done"]
    if unfinished:
        issues.append("Tasks did not finish successfully: " + ", ".join(unfinished))
    failed = []
    for command, (code, _output, missing) in checks:
        sandbox_blocked = bool(missing) and "sandbox" in str(missing).lower()
        if code != 0 and (not missing or sandbox_blocked) and command not in failed:
            failed.append(command)
    if failed:
        issues.append("Required verification failed: " + ", ".join(f"`{cmd}`" for cmd in failed))
    if issues:
        result["complete"] = False
        result["remaining_issues"] = list(result.get("remaining_issues") or [])
        for issue in issues:
            if issue not in result["remaining_issues"]:
                result["remaining_issues"].append(issue)
        if not result.get("summary"):
            result["summary"] = "The project still has unfinished work."
    return result


def first_line(text: str, limit: int = 140) -> str:
    """Return the first non-empty stripped line of text up to `limit` chars."""
    for line in (text or "").splitlines():
        line = line.strip(" -*\t")
        if line:
            return line[:limit]
    return ""


def apply_plan_edits_on_tasks(
    tasks: List[Task], text: str, apply_assignments_fn: Callable[[str], List[str]],
) -> List[str]:
    """Edit pending task fields using concise, shell-quoted plan commands."""
    messages: List[str] = []
    by_id = {t.id.lower(): t for t in tasks}
    for line in str(text or "").splitlines():
        try:
            parts = shlex.split(line)
        except ValueError as ex:
            messages.append("could not parse {!r}: {}".format(line, ex))
            continue
        if not parts:
            continue
        if parts[0].lower() in ("done", "finish", "q"):
            break
        if len(parts) == 1 and "=" in parts[0]:
            messages.extend(apply_assignments_fn(parts[0]))
            continue
        if len(parts) < 3:
            messages.append("use TASK FIELD VALUE, e.g. t2 title \"API tests\"")
            continue
        task = by_id.get(parts[0].lower())
        field_name = parts[1].lower()
        value = " ".join(parts[2:]).strip()
        if task is None:
            messages.append("no task {!r}".format(parts[0]))
            continue
        if task.status != "pending":
            messages.append("{} is already {}".format(task.id, task.status))
            continue
        if field_name == "title":
            task.title = value
        elif field_name == "verify":
            task.verify = "" if value.lower() in ("none", "-") else value
        elif field_name in ("after", "depends_on"):
            deps = [] if value.lower() in ("none", "-") else [x.strip() for x in value.split(",") if x.strip()]
            known = {t.id for t in tasks}
            unknown = [dep for dep in deps if dep not in known]
            if unknown or task.id in deps:
                messages.append("{} has unknown or self dependencies: {}".format(task.id, ", ".join(unknown or [task.id])))
                continue
            by_task_id = {item.id: item for item in tasks}

            def reaches(target_id, wanted, seen):
                if target_id == wanted:
                    return True
                if target_id in seen or target_id not in by_task_id:
                    return False
                seen.add(target_id)
                return any(reaches(parent, wanted, seen) for parent in by_task_id[target_id].depends_on)

            if any(reaches(dep, task.id, set()) for dep in deps):
                messages.append("{} dependencies would create a cycle".format(task.id))
                continue
            task.depends_on = list(dict.fromkeys(deps))
        elif field_name in ("owns", "files"):
            paths = [] if value.lower() in ("none", "-") else [x.strip() for x in value.split(",") if x.strip()]
            normalized = [_norm_path(path) for path in paths]
            if any(path is None for path in normalized):
                messages.append("{} owns paths must stay inside the project".format(task.id))
                continue
            task.owns = list(dict.fromkeys(path for path in normalized if path))
        else:
            messages.append("unknown field {!r}; use title, after, owns, or verify".format(field_name))
            continue
        messages.append("updated {} {}".format(task.id, field_name))
    return messages


def apply_agent_options_to_specs(
    specs: Dict[str, Dict], cfg: TeamConfig, add_dirs: List[str], ag_mod,
) -> Tuple[Dict[str, Dict], List[str]]:
    """Return isolated spec copies carrying chosen models, efforts, extra dirs, and images."""
    copied = {n: dict(s) for n, s in specs.items()}
    warnings: List[str] = []
    for kind, values, args_key, slot in (("model", cfg.models, "model_args", "_model"),
                                         ("lead model", cfg.lead_models, "model_args", "_lead_model"),
                                         ("effort", cfg.effort, "effort_args", "_effort"),
                                         ("lead effort", cfg.lead_effort, "effort_args", "_lead_effort")):
        for name, value in (values or {}).items():
            value = str(value or "").strip()
            if not value:
                continue
            key = name if name in copied else str(name).lower()
            spec = copied.get(key)
            effort_model = spec.get("_model") if spec else None
            if kind == "lead effort" and spec:
                effort_model = spec.get("_lead_model", effort_model)
                if effort_model == "default":
                    effort_model = None
            if spec is None:
                warnings.append(f"{kind} '{value}' for '{name}' ignored: no AI CLI with that id")
            elif kind == "lead model" and value.lower() == "default":
                spec[slot] = "default"
            elif not spec.get(args_key):
                warnings.append(f"{key} has no supported way to set a {kind}; ignoring {kind} '{value}'")
            else:
                if kind in ("effort", "lead effort") and key in ("codex", "muse") and effort_model:
                    from omnicli import model_catalog
                    if (model_catalog.cached_effort_levels(spec, effort_model) is None
                            and model_catalog._bin_is(spec, key)):
                        model_catalog.discover(key, spec)
                if kind in ("effort", "lead effort") and not ag_mod.effort_supported(spec, effort_model, value):
                    levels = ag_mod.effort_levels(spec, effort_model)
                    if key == "codex" and effort_model:
                        reason = (f"catalog support was not confirmed for model '{effort_model}'; "
                                  "run `omnicli models codex --refresh` to refresh it")
                    else:
                        reason = "it accepts " + (", ".join(levels) if levels else "only the CLI default")
                    warnings.append(f"{kind} '{value}' ignored for {key}: {reason}")
                else:
                    spec[slot] = value
    if add_dirs:
        for spec in copied.values():
            if spec.get("add_dir_args"):
                spec["_add_dirs"] = list(add_dirs)
    if getattr(cfg, "images", None):
        for spec in copied.values():
            spec["_images"] = list(cfg.images)
    return copied, warnings


def build_agent_options_summary(
    specs: Dict[str, Dict], lead: str, workers: List[str], add_dirs: List[str], project_dir: Path,
) -> Tuple[Optional[str], List[str]]:
    """Format chosen agent options and any lacking `--add-dir` warnings."""
    chosen = []
    for n, spec in specs.items():
        if n != lead and n not in workers:
            continue
        parts = []
        if n in workers and spec.get("_model"):
            parts.append("worker model " + spec["_model"])
        if n == lead and spec.get("_lead_model"):
            parts.append("lead model " + ("CLI default" if spec["_lead_model"] == "default" else spec["_lead_model"]))
        elif n == lead and spec.get("_model"):
            parts.append("lead inherits worker model " + spec["_model"])
        if n in workers and spec.get("_effort"):
            parts.append("worker effort " + spec["_effort"])
        if n == lead:
            if spec.get("_lead_effort"):
                parts.append("lead effort " + spec["_lead_effort"])
            elif spec.get("_lead_model") == "default" or (
                    spec.get("_lead_model") and spec.get("_lead_model") != spec.get("_model")):
                parts.append("lead effort CLI default")
            elif spec.get("_effort"):
                parts.append("lead inherits worker effort " + spec["_effort"])
        if parts:
            chosen.append(f"{n}: " + ", ".join(parts))
    option_line = f"Agent options: {'; '.join(chosen)}" if chosen else None
    dir_warnings: List[str] = []
    if add_dirs:
        lacking = [w for w in workers if w != "human" and not specs.get(w, {}).get("add_dir_args")]
        if lacking:
            dir_warnings.append(
                f"{', '.join(lacking)} cannot be given extra directories (no --add-dir "
                f"equivalent); it will only work inside {project_dir}"
            )
    return option_line, dir_warnings

