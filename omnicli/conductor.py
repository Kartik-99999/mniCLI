"""
Team conductor: give ONE command to a lead AI CLI; the other AI CLIs on the
device work on its orders until the project is complete.

    plan (lead) -> you approve -> workers build tasks in dependency order
    (in parallel when their files don't overlap) -> verify command ->
    lead reviews each result -> revise or approve -> git checkpoint ->
    lead's final integration check -> follow-up round if needed -> report

All state lives in <project>/.omnicli/team/ so an interrupted run can be resumed.
"""

from __future__ import annotations

import datetime
import json
import math
import os
import shlex
import subprocess
import threading
import time
from dataclasses import asdict
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from omnicli import agents as ag
from omnicli import conductor_execution, ledger, security, workflows
from omnicli import runs as run_registry
from omnicli.conductor_git import GitWorkspaceManager, uncommitted_paths
from omnicli.conductor_prompts import (
    TASK_JSON_SHAPE,
    _workers_block,
    build_final_prompt,
    build_plan_prompt,
    build_red_team_prompt,
    build_review_prompt,
    build_worker_prompt,
    format_checks,
    format_report_markdown,
)
from omnicli.conductor_tasks import (
    _GENERATED_DIRS,
    _GENERATED_FILES,
    GIT_EXCLUDES,
    IGNORE_DIRS,
    MAX_DIFF_CHARS,
    PROBE_TOOLS,
    PY_MODULES,
    SUMMARY_MARKER,
    Task,
    TeamConfig,
    _norm_path,
    apply_agent_options_to_specs,
    apply_plan_edits_on_tasks,
    build_agent_options_summary,
    classify_task,
    enforce_completion_gate,
    extract_summary,
    file_in_scope,
    first_line,
    is_generated_path,
    list_tree,
    missing_dependency,
    normalize_tasks,
    parse_agent_values,
    paths_overlap,
    protected_scope_conflicts,
    resolve_add_dirs,
    tool_report,
    verify_passed,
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
    c_red,
    c_yellow,
    print_table,
)

__all__ = [
    "GIT_EXCLUDES", "IGNORE_DIRS", "MAX_DIFF_CHARS", "PROBE_TOOLS", "PY_MODULES",
    "SUMMARY_MARKER", "TASK_JSON_SHAPE", "Conductor", "GitWorkspaceManager",
    "Task", "TeamConfig", "_GENERATED_DIRS", "_GENERATED_FILES", "_norm_path",
    "_workers_block", "available_tools", "build_final_prompt", "build_plan_prompt",
    "build_red_team_prompt", "build_review_prompt", "build_worker_prompt",
    "classify_task", "enforce_completion_gate", "extract_summary", "file_in_scope",
    "first_line", "format_checks", "format_report_markdown", "is_generated_path",
    "list_tree", "missing_dependency", "normalize_tasks", "parse_agent_values",
    "paths_overlap", "protected_scope_conflicts", "resolve_add_dirs",
    "tool_report", "uncommitted_paths", "verify_passed",
]


def available_tools() -> List[str]:
    """Return installed dev tools reported via `tool_report()`."""
    return tool_report()[0]


class Conductor:
    """Multi-agent project execution coordinator."""

    def __init__(self, cfg: TeamConfig, specs: Optional[Dict[str, Dict]] = None,
                 health: Optional[Dict[str, Dict]] = None, input_fn: Callable[[str], str] = input,
                 verbose: bool = True):
        self.cfg = cfg
        self.specs = specs if specs is not None else ag.load_agent_specs()
        self._health_override = health
        self.input_fn = input_fn
        self.verbose = verbose
        self.dir = Path(cfg.project_dir).expanduser().resolve()
        self.state_dir = self.dir / ".omnicli" / "team"
        self.logs = self.state_dir / "logs"
        self.state_path = self.state_dir / "state.json"
        self.report_path = self.state_dir / "REPORT.md"
        self.lock = threading.RLock()
        self.git_lock = threading.RLock()
        self.stopping = False

        self.goal = cfg.goal
        self.tasks: List[Task] = []
        self.plan_summary = ""
        self.workflows: List[Dict] = []
        self.project_name = ""
        self.protected_paths: List[str] = []
        self.lead: str = ""
        self.workers: List[str] = []
        self.healthy: List[str] = []
        self.down: Dict[str, str] = {}
        self.quota_down = set()
        self.quota_resets: Dict[str, Dict] = ledger.active_quota_resets()
        self.round = 1
        self.final: Dict = {}
        self.started_at = time.time()
        self.git = False
        self._git_ident: List[str] = []
        self.running: Dict[str, Dict] = {}
        self._lead_calls = 0
        # planning | planned | running | stopped | complete | incomplete | failed
        self.phase = "planning"

        if cfg.project_name:
            self.project_name = str(cfg.project_name).strip()
        # budgets: every lead + worker call this session counts; time runs from run()
        self.calls = 0
        self._run_started = time.time()
        self.budget_reason = ""  # set once a call/task is refused because a budget is used up
        self._report_written = False
        self.add_dirs: List[str] = [str(Path(d).expanduser().resolve()) for d in (cfg.add_dirs or [])]
        self._option_warnings: List[str] = []
        self._git_mgr = GitWorkspaceManager(self)
        self._apply_agent_options()

    # ---------------------------------------------------------------- agent options
    def _apply_agent_options(self):
        """Give this run its own spec copies carrying the chosen model / effort / extra dirs."""
        self.specs, warnings = apply_agent_options_to_specs(self.specs, self.cfg, self.add_dirs, ag)
        self._option_warnings.extend(warnings)

    def _report_agent_options(self):
        for w in self._option_warnings:
            self.say(f"{BADGE_WARN} {w}")
        self._option_warnings = []  # warn once
        option_line, dir_warnings = build_agent_options_summary(
            self.specs, self.lead, self.workers, self.add_dirs, self.dir,
        )
        if option_line:
            self.say(f"{BADGE_INFO} {option_line}")
        if self.add_dirs:
            self.say(f"{BADGE_INFO} Extra directories for workers: {', '.join(self.add_dirs)}")
            for msg in dir_warnings:
                self.say(f"{BADGE_WARN} {msg}")

    # ---------------------------------------------------------------- budget & output
    def _budget_hit(self) -> str:
        """Why the session budget is used up ('' if it isn't)."""
        from omnicli.budgets import read_control
        live = read_control(self.dir)
        with self.lock:
            if "max_calls" in live:
                self.cfg.max_calls = int(live["max_calls"] or 0)
            if "max_minutes" in live:
                self.cfg.max_minutes = float(live["max_minutes"] or 0)
            max_calls = int(self.cfg.max_calls or 0)
            max_min = float(self.cfg.max_minutes or 0)
            if max_calls > 0 and self.calls >= max_calls:
                return f"{self.calls}/{max_calls} AI calls"
            if max_min > 0:
                used = (time.time() - self._run_started) / 60
                if used >= max_min:
                    return f"{used:.1f}/{max_min:g} minutes"
            return ""

    def _budget_end(self) -> Optional[float]:
        """Return wall-clock budget deadline from cfg.max_minutes, or None."""
        with self.lock:
            max_min = float(self.cfg.max_minutes or 0)
            return self._run_started + max_min * 60.0 if max_min > 0 else None

    def _reserve_call(self) -> bool:
        """Count one agent call against the budget; False (and remember why) if none is left."""
        with self.lock:
            reason = self._budget_hit()
            if reason:
                if not self.budget_reason:
                    self.budget_reason = reason
                return False
            self.calls += 1
            return True

    def _stop_for_budget(self) -> int:
        with self.lock:
            for t in self.tasks:
                if t.status == "running":
                    t.status = "pending"
            self.phase = "stopped"
            self.save_state()
        self.say(f"\n{BADGE_WARN} Budget reached ({self.budget_reason}); progress saved — "
                 f"continue with: omnicli resume {self.dir}")
        self._notify("Team run paused", "Budget reached; progress is saved.")
        return 3

    def _notify(self, title, message):
        if self.cfg.notify:
            from omnicli.notifications import notify
            notify(title, message)

    def result_summary(self, exit_code: int) -> Dict:
        """Machine-readable outcome of run() (printed by `omnicli team --json`)."""
        with self.lock:
            counts = {k: 0 for k in ("done", "failed", "skipped", "pending")}
            for t in self.tasks:
                k = "pending" if t.status == "running" else t.status
                counts[k] = counts.get(k, 0) + 1
            counts["total"] = len(self.tasks)
            return {
                "dir": str(self.dir),
                "phase": self.phase,
                "complete": self.phase == "complete",
                "exit_code": int(exit_code),
                "tasks": counts,
                "report": str(self.report_path) if self._report_written else None,
                "calls": self.calls,
                "minutes": round((time.time() - self._run_started) / 60, 2),
            }

    def say(self, msg: str = ""):
        """Print `msg` sanitized against terminal escapes when verbose is enabled."""
        if self.verbose:
            with self.lock:
                print(security.sanitize_terminal_text(msg), flush=True)

    # ---------------------------------------------------------------- state
    def save_state(self):
        """Persist `state.json` and update the global runs registry."""
        with self.lock:
            security.ensure_private_dir(self.state_dir, mode=0o700)
            data = {
                "version": 1,
                "goal": self.goal,
                "project_name": self.project_name,
                "plan_summary": self.plan_summary,
                "workflows": self.workflows,
                "lead": self.lead,
                "workers": self.workers,
                "round": self.round,
                "final": self.final,
                "started_at": self.started_at,
                "updated_at": time.time(),
                "phase": self.phase,
                "pid": os.getpid() if self.phase in ("planning", "running") else 0,
                "protected_paths": self.protected_paths,
                "tasks": [asdict(t) for t in self.tasks],
            }
            security.atomic_write_json(self.state_path, data, mode=0o600, private_parent=True)
            run_registry.register_run({
                "dir": str(self.dir),
                "goal": self.goal,
                "project_name": self.project_name,
                "phase": self.phase,
                "lead": self.lead,
                "workers": list(self.workers),
                "tasks_total": len(self.tasks),
                "tasks_done": sum(1 for t in self.tasks if t.status == "done"),
                "tasks_failed": sum(1 for t in self.tasks if t.status == "failed"),
                "round": self.round,
                "started_at": self.started_at,
                "pid": data["pid"],
            })

    def load_state(self) -> bool:
        """Load persisted `state.json` if present."""
        if not self.state_path.exists():
            return False
        text, _trunc, _total = security.safe_read_text(self.state_path, root=self.state_dir, reject_symlinks=True)
        raw_data = json.loads(text)
        data, warnings = security.validate_loaded_state(raw_data, self.dir)
        for w in warnings:
            self.say(f"{BADGE_WARN} state.json: {w}")
        with self.lock:
            self.goal = str(data.get("goal") or self.goal)
            self.project_name = str(self.cfg.project_name or "").strip() or str(data.get("project_name", ""))
            self.plan_summary = str(data.get("plan_summary", ""))
            try:
                self.round = max(1, int(data.get("round", 1)))
            except (TypeError, ValueError):
                self.round = 1
            raw_final = data.get("final")
            self.final = raw_final if isinstance(raw_final, dict) else {}
            try:
                self.started_at = float(data.get("started_at", time.time()))
            except (TypeError, ValueError):
                self.started_at = time.time()
            self.phase = str(data.get("phase", "planned"))
            self.protected_paths = [str(path) for path in data.get("protected_paths", []) if isinstance(path, str)]
            self.tasks = [Task.from_dict(t) for t in data.get("tasks", []) if isinstance(t, dict)]
            self.workflows = workflows.from_plan(data, self.tasks) if data.get("workflows") else []
            for t in self.tasks:
                if t.status == "running":
                    t.status = "pending"
            self._saved_lead = str(data.get("lead", ""))
            raw_workers = data.get("workers", [])
            self._saved_workers = [str(w) for w in raw_workers] if isinstance(raw_workers, list) else []
        return True

    # ---------------------------------------------------------------- git & workspaces
    def _git(self, *args: str, stdin: Optional[str] = None, cwd: Optional[Path] = None) -> subprocess.CompletedProcess:
        return self._git_mgr.run_git(*args, stdin=stdin, cwd=cwd)

    def setup_git(self):
        """Initialize or verify Git baseline and secret excludes."""
        self._git_mgr.setup_git()

    def _ask_yes_no(self, question: str) -> bool:
        try:
            ans = self.input_fn(c_bold(c_yellow(question + " [y/N]: "))).strip().lower()
        except (KeyboardInterrupt, EOFError):
            return False
        return ans in ("y", "yes")

    def _refresh_protected_paths(self) -> List[str]:
        return self._git_mgr.refresh_protected_paths()

    def _dirty_fingerprint(self, root: Optional[Path] = None) -> Dict[str, str]:
        return self._git_mgr.dirty_fingerprint(root)

    def _out_of_scope_changes(self, task: Task, before: Optional[Dict[str, str]],
                              root: Optional[Path] = None) -> List[str]:
        return self._git_mgr.out_of_scope_changes(task, before, root)

    def _reject_unsafe_symlinks_staged(self, workspace: Path) -> None:
        self._git_mgr.reject_unsafe_symlinks_staged(workspace)

    def _changed_files(self, scope: Optional[List[str]]) -> List[str]:
        return self._git_mgr.changed_files(scope)

    def collect_changes(self, scope: Optional[List[str]]) -> Tuple[List[str], str]:
        """(changed files, human-readable diff) since the last checkpoint."""
        return self._git_mgr.collect_changes(scope)

    def _task_workspace(self, task: Task) -> Path:
        return self._git_mgr.task_workspace(task)

    def _collect_workspace_changes(self, workspace: Path, scope: Optional[List[str]]) -> Tuple[List[str], str, str]:
        return self._git_mgr.collect_workspace_changes(workspace, scope)

    def _checkpoint_workspace(self, task: Task, workspace: Path, scope: Optional[List[str]], label: str = "") -> str:
        return self._git_mgr.checkpoint_workspace(task, workspace, scope, label)

    def _remove_task_workspace(self, task: Task) -> None:
        self._git_mgr.remove_task_workspace(task)

    def checkpoint(self, task: Task, scope: Optional[List[str]], label: str = "") -> str:
        """Create a scoped Git checkpoint commit for the completed task."""
        return self._git_mgr.checkpoint(task, scope, label)

    # ---------------------------------------------------------------- team & lead
    def select_team(self) -> bool:
        """Probe agent health and pick the lead engineer and worker roster."""
        order = [n for n in ag.PREFERRED_LEAD_ORDER if n in self.specs] + \
                [n for n in self.specs if n not in ag.PREFERRED_LEAD_ORDER]
        if self._health_override is not None:
            health = self._health_override
        else:
            self.say(f"{BADGE_INFO} Checking which AI CLIs are installed and logged in...")
            health = ag.check_health(self.specs, names=order, force=self.cfg.recheck)

        rows = []
        for n in order:
            h = health.get(n, {})
            if not h.get("installed", True) and not h.get("ok"):
                continue
            state = c_green("ready") if h.get("ok") else c_red("unavailable")
            rows.append([c_bold(c_cyan(n)), self.specs[n].get("name", n), state, c_dim(h.get("reason", ""))])
        if rows and self.verbose:
            print_table(["Agent", "CLI", "Status", "Detail"], rows, title="AI CLIs on this device")

        self.healthy = [n for n in order if health.get(n, {}).get("ok")]
        if not self.healthy:
            self.say(f"{BADGE_FAILED} No AI CLI is usable right now. Log in to at least one (e.g. `claude`, `codex login`, `agy`, `muse login`).")
            return False

        wanted_lead = self.cfg.lead or getattr(self, "_saved_lead", "")
        if wanted_lead and wanted_lead in self.healthy:
            self.lead = wanted_lead
        else:
            if wanted_lead:
                why = health.get(wanted_lead, {}).get("reason", "unknown agent")
                self.say(f"{BADGE_WARN} Lead '{wanted_lead}' is not usable ({why}); choosing another.")
            self.lead = self.healthy[0]

        wanted_workers = self.cfg.workers or getattr(self, "_saved_workers", None) or list(self.healthy)
        self.workers = []
        for w in wanted_workers:
            if str(w).lower() in ("me", "human") and self.cfg.human_worker:
                w = "human"
            if w == "human" and self.cfg.human_worker:
                self.workers.append(w)
            elif w in self.healthy:
                self.workers.append(w)
            else:
                why = health.get(w, {}).get("reason", "unknown agent")
                self.say(f"{BADGE_WARN} Worker '{w}' skipped: {why}")
        if not self.workers:
            self.workers = list(self.healthy)
        if self.cfg.human_worker and "human" not in self.workers:
            self.workers.append("human")
        self.say(f"\n{c_bold('Lead:')} {c_magenta(self.lead)}   {c_bold('Workers:')} {', '.join(c_cyan(w) for w in self.workers)}")
        self._report_agent_options()
        return True

    def _usable(self, name: str) -> bool:
        with self.lock:
            raw_reset = self.quota_resets.get(name, {}).get("reset_at", 0)
            try:
                reset_val = float(raw_reset or 0)
            except (TypeError, ValueError, OverflowError):
                reset_val = 0.0
            if not math.isfinite(reset_val):
                reset_val = 0.0
            if name in self.quota_down and reset_val <= time.time():
                self.quota_down.discard(name)
                self.down.pop(name, None)
            down = name in self.down and name not in self.quota_down
            return name in self.workers and not down and reset_val <= time.time()

    def _vendor(self, name: str) -> str:
        spec = self.specs.get(name, {})
        return str(spec.get("vendor") or ("custom:" + name.lower())).strip().lower()

    def _pick_worker(self, exclude: List[str], category: str = "other") -> Optional[str]:
        """Select an available worker balancing current load with objective category evidence."""
        with self.lock:
            options = [w for w in self.workers if self._usable(w) and w not in exclude]
        if not options:
            return None
        try:
            ranked = ledger.score_candidates(options, category=category or "other")
            scores = {}
            for row in ranked:
                val = float(row.get("score", 0.5))
                scores[row["agent"]] = val if math.isfinite(val) else 0.5
        except Exception:
            scores = {w: 0.5 for w in options}
        with self.lock:
            options = [w for w in self.workers if self._usable(w) and w not in exclude]
            if not options:
                return None
            load = {w: sum(1 for r in self.running.values() if r["agent"] == w) for w in options}
            return min(options, key=lambda w: (load[w], -scores.get(w, 0.5), self.workers.index(w)))

    def _wait_for_worker(self, exclude: Optional[List[str]] = None,
                         category: str = "other") -> Optional[str]:
        """Wait for the earliest known quota reset when every available worker is capped."""
        excluded = set(exclude or ())
        while not self.stopping:
            if self._budget_hit():
                return None
            latest_resets = ledger.active_quota_resets()
            now = time.time()
            with self.lock:
                for agent_name, entry in latest_resets.items():
                    old_raw = self.quota_resets.get(agent_name, {}).get("reset_at", 0)
                    new_raw = entry.get("reset_at", 0)
                    try:
                        old_at = float(old_raw or 0)
                    except (TypeError, ValueError, OverflowError):
                        old_at = 0.0
                    try:
                        new_at = float(new_raw or 0)
                    except (TypeError, ValueError, OverflowError):
                        continue
                    if math.isfinite(new_at) and (not math.isfinite(old_at) or new_at >= old_at):
                        self.quota_resets[agent_name] = entry
            worker = self._pick_worker(list(excluded), category=category)
            if worker:
                return worker
            with self.lock:
                now = time.time()
                resets = []
                for name in self.workers:
                    if name in excluded:
                        continue
                    if name in self.down and name not in self.quota_down:
                        continue
                    raw_at = self.quota_resets.get(name, {}).get("reset_at", 0)
                    try:
                        reset_val = float(raw_at or 0)
                    except (TypeError, ValueError, OverflowError):
                        continue
                    if math.isfinite(reset_val) and reset_val > now:
                        resets.append(reset_val)
            if not resets:
                return None
            if self._budget_hit() or self.stopping:
                return None
            reset_at = min(resets)
            budget_end = self._budget_end()
            if budget_end is not None and reset_at >= budget_end:
                return None
            delay = max(0.0, reset_at - time.time())
            if delay <= 0:
                continue
            try:
                reset_text = datetime.datetime.fromtimestamp(reset_at).astimezone().strftime("%I:%M %p").lstrip("0")
            except (OSError, OverflowError, ValueError):
                reset_text = "soon"
            self.say(f"{BADGE_WARN} Work queued until an agent's usage resets at {reset_text}; waiting (Ctrl-C to pause).")
            if budget_end is not None:
                delay = min(delay, max(0.0, budget_end - time.time()))
            time.sleep(min(30.0, delay))
        return None

    def _mark_down(self, name: str, reason: str):
        with self.lock:
            if name not in self.down:
                self.down[name] = reason
                self.say(f"{BADGE_WARN} {name} taken off the team for this run: {reason}")
        if self._health_override is None:
            ag.mark_unhealthy(name, reason)

    def _mark_quota_capped(self, name: str, reason: str, reset_at: float):
        try:
            reset_val = float(reset_at)
        except (TypeError, ValueError, OverflowError):
            return
        if not math.isfinite(reset_val):
            return
        with self.lock:
            self.quota_resets[name] = {"reset_at": reset_val, "reason": reason, "observed_at": time.time()}
            self.quota_down.add(name)
            self.down[name] = reason
        try:
            reset_str = datetime.datetime.fromtimestamp(reset_val).astimezone().strftime("%I:%M %p").lstrip("0")
        except (OSError, OverflowError, ValueError):
            reset_str = "later"
        self.say(f"{BADGE_WARN} {name} usage resets at {reset_str}; routing work to another agent.")

    def _run_red_team(self, task: Task, builder: str, workspace: Path, on_line=None) -> None:
        conductor_execution.run_red_team(self, task, builder, workspace, on_line=on_line)

    def ask_lead(self, kind: str, prompt: str, required_key: str,
                 exclude_vendor: Optional[str] = None, workspace: Optional[Path] = None,
                 validate: Optional[Callable[[Dict], str]] = None) -> Optional[Dict]:
        """Ask the lead for a JSON decision; on failure fall back to another healthy agent as lead."""
        return conductor_execution.ask_lead_request(
            self, kind, prompt, required_key,
            exclude_vendor=exclude_vendor, workspace=workspace, validate=validate,
        )

    # ---------------------------------------------------------------- plan
    def plan(self) -> bool:
        """Ask the lead engineer to decompose the goal into validated Tasks."""
        self.say(f"\n{BADGE_INFO} {c_magenta(self.lead)} is planning the project...")
        have, missing = tool_report()
        plan_specs = dict(self.specs)
        if self.cfg.human_worker:
            plan_specs["human"] = {"name": "You", "strengths": "product judgment, hands-on implementation, and domain knowledge"}
        self.protected_paths = uncommitted_paths(self.dir)
        prompt = build_plan_prompt(self.goal, self.dir, plan_specs, self.workers, have, self.cfg.max_tasks, missing,
                                   ledger.skill_recommendations(), self.protected_paths)
        plan_workers = list(self.workers) + (["human"] if self.cfg.human_worker else [])
        for attempt in range(2):
            data = self.ask_lead("plan", prompt, "tasks")
            if not data or not isinstance(data.get("tasks"), list) or not data["tasks"]:
                if not self.budget_reason:
                    self.say(f"{BADGE_FAILED} The lead did not return a usable plan. Raw replies are in {self.logs}")
                return False
            tasks = normalize_tasks(data["tasks"], plan_workers, max_tasks=self.cfg.max_tasks, round_no=1)
            conflicts = protected_scope_conflicts(tasks, self.protected_paths)
            if conflicts:
                problem = "PLAN REJECTED FOR FILE OWNERSHIP CONFLICTS: " + "; ".join(conflicts)
            else:
                try:
                    self.workflows = workflows.from_plan(data, tasks)
                    self.tasks = tasks
                    self.project_name = (str(self.cfg.project_name or "").strip()
                                         or str(data.get("project_name") or self.dir.name))
                    self.plan_summary = str(data.get("summary") or "")
                    break
                except ValueError as ex:
                    problem = str(ex)
            self.say(f"{BADGE_WARN} {problem}")
            if attempt:
                return False
            prompt += "\n\n" + problem + "\nReturn a complete corrected plan."
        self.save_state()
        return bool(self.tasks)

    def show_plan(self, tasks: Optional[List[Task]] = None, title: str = "Team plan"):
        """Display planned tasks and any verification or protection notices."""
        tasks = tasks if tasks is not None else self.tasks
        if self.plan_summary and tasks is self.tasks:
            self.say(f"\n{c_bold('Approach:')} {self.plan_summary}")
        if tasks is self.tasks and self.workflows:
            self.say(c_bold("User workflows:") + "\n" + workflows.describe(self.workflows))
        if tasks is self.tasks and self.protected_paths:
            if self.cfg.use_git:
                self.say(f"{BADGE_INFO} Detected {len(self.protected_paths)} active-edit path(s). OmniCLI will preserve them and run worker tasks in isolated Git worktrees.")
            else:
                self.say(f"{BADGE_WARN} Detected {len(self.protected_paths)} active-edit path(s). Git checkpoints are required to isolate worker tasks safely.")
        rows = []
        for t in tasks:
            rows.append([
                c_bold(t.id), c_cyan(t.assignee), t.title[:58],
                ",".join(t.depends_on) or "-",
                (", ".join(t.owns)[:28] or c_dim("(runs alone)")),
                (t.verify[:34] + ("…" if len(t.verify) > 34 else "") if t.verify else c_dim("-")),
            ])
        if self.verbose:
            print_table(["ID", "Worker", "Task", "After", "Owns", "Verify"], rows, title=title)
            checks = [t for t in tasks if t.verify]
            if checks:
                self.say(c_bold("Commands that will run on your machine to check tasks:"))
                for t in checks:
                    self.say(f"  {c_bold(t.id)}  {t.verify}")
            for t in tasks:
                if t.verify_note:
                    self.say(f"{BADGE_WARN} {t.id}: the lead's check command was dropped ({t.verify_note}); "
                             "the lead will review this task by reading the code.")

    def confirm(self) -> bool:
        """Prompt user to approve or edit the planned task breakdown."""
        if self.cfg.auto_approve:
            return True
        while True:
            try:
                ans = self.input_fn(c_bold(c_yellow("Start the team on this plan? [Y/n/e = edit who does what]: "))).strip().lower()
            except (KeyboardInterrupt, EOFError):
                return False
            if ans in ("e", "edit"):
                self.edit_assignments()
                self.show_plan()
                continue
            return ans in ("", "y", "yes")

    def apply_assignments(self, text: str) -> List[str]:
        """Apply 't2=codex t3=muse' to pending tasks. Returns messages describing what happened."""
        msgs: List[str] = []
        by_id = {t.id.lower(): t for t in self.tasks}
        for tok in text.replace(",", " ").split():
            if "=" not in tok:
                msgs.append(f"skipped '{tok}' (use task=agent, e.g. t2=codex)")
                continue
            tid, agent = (x.strip() for x in tok.split("=", 1))
            t = by_id.get(tid.lower())
            agent = agent.lower()
            if t is None:
                msgs.append(f"no task '{tid}' (tasks: {', '.join(x.id for x in self.tasks)})")
            elif t.status != "pending":
                msgs.append(f"{t.id} is already {t.status}")
            elif agent not in self.healthy:
                msgs.append(f"{agent} isn't ready (ready: {', '.join(self.healthy)})")
            else:
                if agent not in self.workers:
                    self.workers.append(agent)
                t.assignee = agent
                msgs.append(f"{t.id} -> {agent}")
        self.save_state()
        return msgs

    def edit_assignments(self):
        """Interactive prompt to adjust pending task assignments or metadata."""
        self.say(c_dim("Edit one item per line: t2=codex, t2 title \"API tests\", t2 after t1, "
                       "t2 owns src/api, or t2 verify \"python3 -m unittest\". Enter 'done' to finish."))
        try:
            text = self.input_fn(c_bold("Edit plan: ")).strip()
        except (KeyboardInterrupt, EOFError):
            return
        for m in self.apply_plan_edits(text):
            self.say(f"  {m}")

    def apply_plan_edits(self, text: str) -> List[str]:
        """Edit pending task fields using concise, shell-quoted plan commands."""
        messages = apply_plan_edits_on_tasks(self.tasks, text, self.apply_assignments)
        self.save_state()
        return messages

    def approve_task_preview(self, task: Task, agent: str, files: List[str], changes: str):
        """Show the proposed task diff and return (approve|revise|reject, feedback)."""
        self.say(f"\n{c_bold('Task preview:')} {task.id} · {agent} · {task.title}")
        self.say("Changed files: " + (", ".join(files) if files else "(no tracked changes detected)"))
        self.say((changes or "(empty diff)")[:MAX_DIFF_CHARS])
        with self.lock:
            try:
                choice = self.input_fn("Keep this change? [Y/es, r/evise, n/o]: ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                return "reject", "approval input ended"
            if choice in ("", "y", "yes"):
                return "approve", ""
            if choice in ("r", "revise"):
                try:
                    note = self.input_fn("What should the worker change? ").strip()
                except (EOFError, KeyboardInterrupt):
                    note = ""
                return "revise", note or "Please revise the proposed changes."
            return "reject", "user rejected the proposed changes"

    # ---------------------------------------------------------------- execution
    def _deps_done(self, t: Task) -> bool:
        return conductor_execution.deps_done(self.tasks, t)

    def _skip_blocked(self):
        conductor_execution.skip_blocked(self)

    def _can_start(self, t: Task, running: List[Task]) -> bool:
        return conductor_execution.can_start(t, running)

    def execute(self) -> None:
        """Schedule and run pending tasks in dependency order."""
        conductor_execution.execute_pool(self)

    def _heartbeat(self):
        conductor_execution.heartbeat(self)

    def _run_task_safe(self, t: Task):
        conductor_execution.execute_task_safe(self, t)

    def _record_task_outcome(self, task: Task) -> None:
        conductor_execution.record_task_outcome(self, task)

    def run_verify(self, t: Task, cwd: Optional[Path] = None) -> Optional[Tuple[int, str, str]]:
        """(exit code, output tail, missing-dependency explanation or '')."""
        return conductor_execution.run_verify_cmd(self, t, cwd=cwd)

    def workflow_issues(self, commands, workspace):
        """Run user-workflow checks and return {command: issue_description}."""
        return conductor_execution.workflow_issues_for(self, commands, workspace)

    def _run_task(self, t: Task):
        conductor_execution.execute_task(self, t)

    # ---------------------------------------------------------------- final & report
    def final_check(self) -> Dict:
        """Re-run checks and ask the lead to assess overall project completion."""
        can_add = self.round < self.cfg.max_rounds
        checks: List[Tuple[str, Tuple[int, str, str]]] = []
        for cmd in dict.fromkeys(t.verify for t in self.tasks if t.verify and t.status in ("done", "failed")):
            res = self.run_verify(Task(id="final", title="final", assignee="", instructions="", verify=cmd))
            if res is not None:
                checks.append((cmd, res))
            else:
                checks.append((cmd, (126, "verification command refused or missing target path", "")))
        if checks:
            passed = sum(1 for _, r in checks if r[0] == 0)
            self.say(f"{BADGE_INFO} re-ran {len(checks)} verify command(s) on the finished project: {passed} passed")
        self.say(f"\n{BADGE_INFO} {c_magenta(self.lead)} is checking the whole project (round {self.round})...")
        data = self.ask_lead("final", build_final_prompt(
            self.goal, self.dir, self.tasks, self.workers, self.specs, self.round, can_add, self.cfg.max_tasks,
            checks, self.workflows), "complete", validate=lambda reply: workflows.final_reply_error(reply, self.workflows))
        reviewed = data is not None
        if data is None:
            data = {"complete": False, "summary": "Final review unavailable.", "how_to_run": "",
                    "remaining_issues": ["The integrated result still needs review."], "followup_tasks": []}
        data["complete"] = data.get("complete") is True
        issues = data.get("remaining_issues")
        data["remaining_issues"] = [i for i in issues if isinstance(i, str) and i.strip()] if isinstance(issues, list) else []
        data = enforce_completion_gate(data, self.tasks, checks)
        rows = workflows.assess(self.workflows, self.tasks, checks, data)
        data["workflow_results"] = rows
        gaps = [r for r in rows if r["status"] != "met"]
        for row in gaps:
            data["remaining_issues"].append("{id} {scenario} — {status}: {evidence}".format(**row))
        if data["remaining_issues"] or data.get("followup_tasks"):
            data["complete"] = False
        if gaps:
            if reviewed and can_add and not data.get("followup_tasks") and not self.budget_reason:
                have, missing = tool_report()
                prompt = build_plan_prompt(self.goal, self.dir, self.specs, self.workers, have, self.cfg.max_tasks,
                                           missing, protected_paths=self.protected_paths)
                prompt += ("\nPlan only the repairs for these observed workflow gaps. Preserve passing workflows "
                           "and existing checks. For a workflow without a runnable check, add a task that exercises "
                           "the scenario and names it in that task's instructions.\n" +
                           "\n".join(data["remaining_issues"]))
                repair = self.ask_lead("repair-plan", prompt, "tasks")
                data["followup_tasks"] = (repair or {}).get("tasks", [])
        if not can_add:
            data["followup_tasks"] = []
        return data

    def write_report(self) -> Path:
        """Write redacted Markdown summary report to `.omnicli/team/REPORT.md`."""
        dur = int(time.time() - self.started_at)
        raw_md = format_report_markdown(
            self.project_name or self.dir.name, self.goal, self.dir,
            self.lead, self.workers, self.round, dur, self.plan_summary,
            self.final, self.tasks, self.down, self.logs,
        )
        security.ensure_private_dir(self.state_dir, mode=0o700)
        report_text = security.redact_secrets(raw_md, redact_paths=False)
        security.atomic_write_text(self.report_path, report_text, mode=0o600, private_parent=True)
        self._report_written = True
        return self.report_path

    def print_summary(self):
        """Print final results table and next-step guidance."""
        if not self.verbose:
            return
        rows = []
        for t in self.tasks:
            st = {"done": c_green("DONE"), "failed": c_red("FAILED"), "skipped": c_dim("SKIPPED")}.get(t.status, t.status)
            rows.append([t.id, t.title[:50], c_cyan(t.agent_used or t.assignee), st, str(len(t.attempts)),
                         f"{t.duration_sec / 60:.1f}m", t.commit or "-"])
        print_table(["ID", "Task", "Worker", "Status", "Tries", "Time", "Commit"], rows, title="Team results")
        complete = bool(self.final.get("complete"))
        head = c_green("PROJECT COMPLETE") if complete else c_yellow("PROJECT NOT FULLY COMPLETE")
        self.say(f"{c_bold(head)} - {self.final.get('summary', '')}")
        if self.final.get("how_to_run"):
            self.say(f"\n{c_bold('How to run:')}\n{self.final['how_to_run']}")
        for i in self.final.get("remaining_issues") or []:
            self.say(f"  {c_yellow('•')} {i}")
        self.say(f"\n{c_dim('Report: ' + str(self.report_path))}")

    def run(self) -> int:
        """0 complete/planned, 1 could not start or plan, 2 incomplete, 3 budget reached, 130 Ctrl-C."""
        self._run_started = time.time()
        self.dir.mkdir(parents=True, exist_ok=True)
        resumed = False
        if self.cfg.resume:
            if not self.load_state():
                self.say(f"{BADGE_FAILED} Nothing to resume in {self.dir} (no .omnicli/team/state.json).")
                return 1
            resumed = True
            self.say(f"{BADGE_INFO} Resuming: {c_bold(self.goal)}")
        elif self.state_path.exists():
            self.say(f"{BADGE_WARN} {self.dir} already has a team run. Use --resume to continue it; starting a new plan.")

        if not self.select_team():
            return 1

        try:
            if not resumed or not self.tasks:
                self.phase = "planning"
                self.save_state()  # visible to `omnicli status` / `runs` while the lead plans
                if not self.plan():
                    if self.budget_reason:
                        return self._stop_for_budget()
                    self.phase = "failed"
                    if self.state_path.exists() or self.tasks:
                        self.save_state()
                    return 1
                self.phase = "planned"
                self.save_state()
                self.show_plan()
                if self.cfg.plan_only:
                    self.say(f"\n{BADGE_INFO} Plan saved. Run it with: omnicli resume {shlex.quote(str(self.dir))}")
                    return 0
                if not self.confirm():
                    self.say(f"{BADGE_INFO} Not started. The plan is saved; run `omnicli resume {shlex.quote(str(self.dir))}` to execute it.")
                    return 0
            else:
                self.show_plan(title="Resumed plan")
                if self.cfg.confirm_saved_plan and not self.confirm():
                    self.say(f"{BADGE_INFO} Not started. The plan is saved; run `omnicli resume {shlex.quote(str(self.dir))}` when ready.")
                    return 0
                if self.cfg.plan_only:
                    return 0

            conflicts = self._refresh_protected_paths()
            if conflicts:
                self.phase = "planned"
                self.save_state()
                self.say(f"{BADGE_FAILED} Files changed while the plan was waiting for approval, and the plan now overlaps them: "
                         + "; ".join(conflicts))
                self.say(c_dim("No tasks were started. Re-plan after the other edits finish."))
                return 1
            if self.protected_paths:
                if not self.cfg.use_git:
                    self.phase = "planned"
                    self.save_state()
                    self.say(f"{BADGE_FAILED} Active edits are protected. Enable Git checkpoints to run workers in isolated worktrees, or wait until those edits finish.")
                    return 1
                self.cfg.use_worktrees = True
            self.setup_git()  # after approval: nothing is created or committed for a plan you decline
            if self.cfg.use_worktrees and not self.git:
                self.phase = "planned"
                self.save_state()
                self.say(f"{BADGE_FAILED} Could not create isolated Git worktrees. The project was left unchanged.")
                return 1
            self.phase = "running"
            self.save_state()
            while True:
                todo = sum(1 for t in self.tasks if t.status == "pending")
                header = f"=== Round {self.round}: {todo} task(s) to do ==="
                self.say(f"\n{c_bold(c_magenta(header))}")
                self.execute()
                if self.stopping:
                    break
                self.budget_reason = self.budget_reason or self._budget_hit()
                if self.budget_reason:
                    return self._stop_for_budget()
                final = self.final_check()
                if self.budget_reason:  # the final check itself was cut short; redo it on resume
                    return self._stop_for_budget()
                self.final = final
                self.save_state()
                followups = self.final.get("followup_tasks") or []
                if self.final.get("complete") or not followups or self.round >= self.cfg.max_rounds:
                    break
                self.round += 1
                new = normalize_tasks(followups, [w for w in self.workers if w not in self.down] or self.workers,
                                      existing_ids=[t.id for t in self.tasks], prefix=f"r{self.round}-t",
                                      max_tasks=self.cfg.max_tasks, round_no=self.round)
                if not new:
                    break
                conflicts = protected_scope_conflicts(new, self.protected_paths)
                if conflicts:
                    issue = ("Follow-up work was not started because it overlaps files already being edited: "
                             + "; ".join(conflicts))
                    self.final["complete"] = False
                    self.final["remaining_issues"] = list(self.final.get("remaining_issues") or []) + [issue]
                    self.say(f"{BADGE_WARN} {issue}")
                    self.save_state()
                    break
                self.tasks.extend(new)
                self.save_state()
                self.say(f"\n{BADGE_INFO} The lead found more to do: {len(new)} follow-up task(s).")
                self.show_plan(new, title=f"Round {self.round} follow-ups")
        except KeyboardInterrupt:
            self.stopping = True
            ag.kill_all()
            with self.lock:
                for t in self.tasks:
                    if t.status == "running":
                        t.status = "pending"
                self.phase = "stopped"
                self.save_state()
            self.say(f"\n{BADGE_WARN} Stopped. Progress is saved; continue with: omnicli resume {shlex.quote(str(self.dir))}")
            return 130

        if self.stopping:
            with self.lock:
                for t in self.tasks:
                    if t.status == "running":
                        t.status = "pending"
                self.phase = "stopped"
                self.save_state()
            return 130

        self.phase = "complete" if self.final.get("complete") else "incomplete"
        self.save_state()
        self.write_report()
        self.print_summary()
        self._notify("Team run finished", "{}: {}".format(self.project_name, self.phase))
        return 0 if self.final.get("complete") else 2
