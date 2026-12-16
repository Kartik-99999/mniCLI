"""Git checkpoint, worktree isolation, symlink safety, and scope diffing for Team Conductor."""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from omnicli import security
from omnicli.conductor_tasks import (
    GIT_EXCLUDES,
    MAX_DIFF_CHARS,
    Task,
    file_in_scope,
    is_generated_path,
    protected_scope_conflicts,
)
from omnicli.ui import BADGE_FAILED, BADGE_INFO, BADGE_WARN, c_dim


def _repo_prefix(root: Path) -> str:
    """Relative prefix of `root` inside its enclosing Git repo (`""` when root is repo top)."""
    try:
        r = subprocess.run(
            security.safe_git_argv("rev-parse", "--show-prefix"),
            cwd=str(root),
            env=security.safe_git_env(),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5,
        )
        if r.returncode == 0:
            pref = r.stdout.strip().replace("\\", "/")
            if pref and not pref.endswith("/"):
                pref += "/"
            return pref
    except Exception:
        pass
    return ""


def uncommitted_paths(root: Path, limit: Optional[int] = None) -> List[str]:
    """List user/other-agent changes so the lead can keep its plan out of their files."""
    try:
        result = subprocess.run(
            security.safe_git_argv("status", "--porcelain", "-z", "--untracked-files=all", "--", "."),
            cwd=str(root),
            env=security.safe_git_env(),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except Exception:
        return []
    if result.returncode:
        return []
    prefix = _repo_prefix(root)

    def _rel(raw: str) -> str:
        p = raw.replace("\\", "/")
        if prefix and p.startswith(prefix):
            p = p[len(prefix):]
        return p

    records = result.stdout.split("\0")
    found = []
    index = 0
    while index < len(records):
        record = records[index]
        index += 1
        if len(record) < 4 or record[2] != " ":
            continue
        path = _rel(record[3:])
        if path and not (path == ".omnicli" or path.startswith(".omnicli/")):
            found.append(path)
        if "R" in record[:2] or "C" in record[:2]:
            if index < len(records) and records[index]:
                found.append(_rel(records[index]))
                index += 1
    paths = list(dict.fromkeys(found))
    return paths if limit is None else paths[:max(0, int(limit))]


class GitWorkspaceManager:
    """Manages Git repositories, worktree isolation, symlink checks, and task checkpoints."""

    def __init__(self, host) -> None:
        self._host = host

    def run_git(self, *args: str, stdin: Optional[str] = None,
                cwd: Optional[Path] = None) -> subprocess.CompletedProcess:
        """Execute a git command safely without shell or credential-prompt hangs."""
        run_kwargs = dict(
            cwd=str(cwd or self._host.dir),
            env=security.safe_git_env(),
            capture_output=True,
            text=True,
            timeout=60,
        )
        if stdin is not None:
            run_kwargs["input"] = stdin
        else:
            run_kwargs["stdin"] = subprocess.DEVNULL
        return subprocess.run(security.safe_git_argv(*args), **run_kwargs)

    def setup_git(self) -> None:
        """Initialize or verify Git baseline and secret excludes before task execution."""
        h = self._host
        if not h.cfg.use_git or not shutil.which("git"):
            h.git = False
            return
        inside = h._git("rev-parse", "--is-inside-work-tree").returncode == 0
        created = False
        if not inside:
            if h._git("init", "-q").returncode != 0:
                h.git = False
                return
            created = True
        h.git = True
        if not created:
            cfg_probe = h._git("config", "--local", "--name-only", "--get-regexp",
                               r"^(filter\.|merge\.[^.]+\.driver|core\.worktree|uploadpack\.packObjectsHook)")
            if cfg_probe.returncode == 0 and cfg_probe.stdout.strip():
                bad_keys = ", ".join(cfg_probe.stdout.strip().splitlines()[:4])
                h.git = False
                h.say(f"{BADGE_WARN} disabled git checkpoints: untrusted local .git/config key(s) ({bad_keys})")
                return
            top = h._git("rev-parse", "--show-toplevel")
            if top.returncode == 0 and top.stdout.strip():
                top_real = Path(os.path.realpath(top.stdout.strip()))
                dir_real = Path(os.path.realpath(str(h.dir)))
                if dir_real != top_real and top_real not in dir_real.parents:
                    h.git = False
                    h.say(f"{BADGE_WARN} disabled git checkpoints: repository root mismatch")
                    return
        git_dir = Path(h._git("rev-parse", "--absolute-git-dir").stdout.strip() or h.dir / ".git")
        if security.is_within(h.dir, git_dir, allow_root=False, reject_symlinks=False):
            exclude = git_dir / "info" / "exclude"
            try:
                if security.is_within(git_dir, exclude, reject_symlinks=True):
                    current = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
                    missing = [e for e in GIT_EXCLUDES if e not in current.splitlines()]
                    if missing:
                        content = current.rstrip("\n") + "\n# added by omnicli team\n" + "\n".join(missing) + "\n"
                        security.atomic_write_text(exclude, content, mode=0o600, private_parent=False)
            except Exception:
                pass
        h._git_ident = []
        if not h._git("config", "user.email").stdout.strip():
            h._git_ident = ["-c", "user.name=OmniCLI", "-c", "user.email=omnicli@localhost"]
        has_head = h._git("rev-parse", "--verify", "-q", "HEAD").returncode == 0
        dirty = bool(h._git("status", "--porcelain", "--", ".").stdout.strip())
        if not dirty:
            return
        if h.cfg.use_worktrees and h.protected_paths:
            if not has_head:
                h.git = False
                h.say(f"{BADGE_FAILED} Active edits are protected, but isolated worktrees need an existing Git commit.")
                h.say(c_dim("Create a commit before starting the team, or wait until the active edits are finished."))
                return
            current_paths = uncommitted_paths(h.dir)
            unknown = [path for path in current_paths if path not in h.protected_paths]
            if unknown:
                h.git = False
                h.say(f"{BADGE_FAILED} New files appeared after the plan; refusing to baseline-commit them automatically.")
                h.say(c_dim("Re-plan so OmniCLI can protect the latest edits."))
                return
            h.say(f"{BADGE_INFO} Leaving {len(current_paths)} protected path(s) untouched in the main checkout; workers will use isolated worktrees from HEAD.")
            return
        files = [line[len("add '"):-1] if line.startswith("add '") else line
                 for line in h._git("add", "-A", "--dry-run", "--", ".").stdout.splitlines() if line.strip()]
        if created or not has_head:
            question = (f"OmniCLI saves a git checkpoint after every task. To start, it would commit these "
                        f"{len(files)} existing file(s) as a baseline:")
        else:
            question = (f"{h.dir} has {len(files)} uncommitted change(s). OmniCLI would commit them as a "
                        "baseline before the team starts:")
        h.say(question)
        for f in files[:20]:
            h.say(f"  {f}")
        if len(files) > 20:
            h.say(c_dim(f"  ... and {len(files) - 20} more"))
        if not h.cfg.auto_approve and not h._ask_yes_no("Commit them as a baseline?"):
            h.git = False
            if created:
                shutil.rmtree(h.dir / ".git", ignore_errors=True)  # only the repo we just made
            h.say(f"{BADGE_INFO} No git checkpoints this run (nothing was committed). "
                  "Use --no-git to skip this question next time.")
            return
        h._git("add", "-A", "--", ".")
        h._git(*h._git_ident, "commit", "-q", "-m", "omnicli: baseline before team run")

    def refresh_protected_paths(self) -> List[str]:
        """Add files changed since planning and report any newly conflicting task scopes."""
        h = self._host
        current = uncommitted_paths(h.dir)
        new_paths = [path for path in current if path not in h.protected_paths]
        if new_paths:
            h.protected_paths = list(dict.fromkeys(h.protected_paths + new_paths))
        return protected_scope_conflicts(h.tasks, new_paths)

    def dirty_fingerprint(self, root: Optional[Path] = None) -> Dict[str, str]:
        """{path: content fingerprint} for every uncommitted, non-generated path in root."""
        base = root or self._host.dir
        prints: Dict[str, str] = {}
        for rel in uncommitted_paths(base):
            if is_generated_path(rel):
                continue
            path = base / rel
            try:
                if path.is_symlink():
                    try:
                        prints[rel] = f"<symlink:{os.readlink(str(path))}>"
                    except OSError:
                        prints[rel] = "<symlink>"
                elif path.is_file():
                    st = path.stat()
                    prints[rel] = (hashlib.sha1(path.read_bytes()).hexdigest() if st.st_size <= 4_000_000
                                   else f"{st.st_size}:{st.st_mtime_ns}")
                else:
                    prints[rel] = "<dir>" if path.is_dir() else "<deleted>"
            except OSError:
                prints[rel] = "<unreadable>"
        return prints

    def out_of_scope_changes(
        self, task: Task, before: Optional[Dict[str, str]], root: Optional[Path] = None,
    ) -> List[str]:
        """Files changed while `task` ran outside its scope (checked in both shared and worktree modes)."""
        if before is None:
            return []
        h = self._host
        base = root or h.dir
        after = h._dirty_fingerprint(base)
        others: List[List[str]] = []
        if base == h.dir:
            with h.lock:
                others = [o.owns for o in h.tasks if o is not task and o.owns and o.status == "running"]
        return [path for path in sorted(set(before) | set(after))
                if before.get(path) != after.get(path)
                and not file_in_scope(path, task.owns)
                and not any(file_in_scope(path, owns) for owns in others)]

    def reject_unsafe_symlinks_staged(self, workspace: Path) -> None:
        """Fail closed if staged changes contain a symlink pointing outside workspace."""
        res = self._host._git("diff", "--cached", "--raw", "-z", "--relative", cwd=workspace)
        if res.returncode != 0:
            raise RuntimeError("failed to verify staged paths for unsafe symlinks")
        raw = res.stdout
        tokens = [t for t in raw.split("\0") if t]
        i = 0
        while i < len(tokens):
            meta = tokens[i]
            if not meta.startswith(":"):
                i += 1
                continue
            parts = meta[1:].split()
            status = parts[4] if len(parts) >= 5 else ""
            if status.startswith(("R", "C")):
                if i + 2 >= len(tokens):
                    break
                rel_path = tokens[i + 2]
                i += 3
            else:
                if i + 1 >= len(tokens):
                    break
                rel_path = tokens[i + 1]
                i += 2
            if len(parts) >= 2 and (parts[1] == "120000" or parts[0] == "120000"):
                cand = workspace / rel_path
                if not security.is_within(workspace, cand, allow_root=False, reject_symlinks=False):
                    self._host._git("reset", "-q", "--", ":(literal)" + rel_path, cwd=workspace)
                    raise RuntimeError(f"refusing symlink escaping workspace: {rel_path}")
                try:
                    resolved = Path(os.path.realpath(str(cand)))
                    ws_real = Path(os.path.realpath(str(workspace)))
                    resolved.relative_to(ws_real)
                except ValueError:
                    self._host._git("reset", "-q", "--", ":(literal)" + rel_path, cwd=workspace)
                    raise RuntimeError(f"refusing external symlink '{rel_path}' in workspace changes")

    def changed_files(self, scope: Optional[List[str]]) -> List[str]:
        """Stage and return modified tracked/untracked files limited to `scope`."""
        h = self._host
        if scope:
            pathspec = []
            for path in scope:
                if not path:
                    pathspec.append(".")
                elif os.path.lexists(h.dir / path) or h._git("ls-files", "--", ":(literal)" + path).stdout.strip():
                    pathspec.append(":(literal)" + path)
            if not pathspec:
                return []
        else:
            pathspec = ["."]
        h._git("add", "-A", "--", *pathspec)
        h._reject_unsafe_symlinks_staged(h.dir)
        out = h._git("diff", "--cached", "--name-only", "--relative", "--", ".").stdout
        files = [f for f in out.splitlines() if f.strip()]
        if scope is not None:
            files = [f for f in files if file_in_scope(f, scope)]
        return files

    def collect_changes(self, scope: Optional[List[str]]) -> Tuple[List[str], str]:
        """(changed files, human-readable diff) since the last checkpoint, limited to scope if given."""
        h = self._host
        if not h.git:
            return [], ""
        with h.git_lock:
            files = h._changed_files(scope)
            if not files:
                return [], ""
            spec = [":(literal)" + path for path in (files if len(files) <= 300 else (scope or ["."]))]
            stat = h._git("diff", "--cached", "--stat", "--relative", "--", *spec).stdout
            diff = h._git("diff", "--cached", "--relative", "--", *spec).stdout
        if len(diff) > MAX_DIFF_CHARS:
            diff = diff[:MAX_DIFF_CHARS] + f"\n... (diff truncated, {len(diff)} chars total - read the files directly for more)"
        return files, f"{stat.strip()}\n\n{diff}".strip()

    def task_workspace(self, task: Task) -> Path:
        """Create or reuse a detached Git worktree for one task."""
        h = self._host
        if not h.cfg.use_worktrees:
            return h.dir
        if not h.git:
            raise RuntimeError("isolated workspaces require git checkpoints; remove --no-git or disable --worktrees")
        wt_root = h.state_dir / "worktrees"
        if task.workspace:
            existing = Path(task.workspace)
            if security.is_within(wt_root, existing, reject_symlinks=True) and existing.is_dir() and (existing / ".git").exists():
                return existing
        dirty_paths = uncommitted_paths(h.dir)
        if dirty_paths:
            unexpected = [path for path in dirty_paths if path not in h.protected_paths]
            conflicts = protected_scope_conflicts([task], dirty_paths)
            if unexpected or conflicts:
                raise RuntimeError("isolated workspace cannot start: project files changed after planning or overlap "
                                   "this task's owned paths")
        safe_tid = security.sanitize_id_token(task.id, fallback="task")
        security.ensure_private_dir(wt_root, mode=0o700)
        workspace = security.resolve_within(wt_root, safe_tid, reject_symlinks=True)
        with h.git_lock:
            has_head = h._git("rev-parse", "--verify", "-q", "HEAD").returncode == 0
            if not has_head:
                baseline = h._git(*h._git_ident, "commit", "--allow-empty", "-q", "-m",
                                  "omnicli: isolated-worktree baseline")
                if baseline.returncode:
                    raise RuntimeError("could not create the Git baseline for worktrees: {}".format(
                        (baseline.stderr or baseline.stdout).strip()))
            result = h._git("worktree", "add", "--detach", str(workspace), "HEAD")
        if result.returncode:
            raise RuntimeError("could not create task worktree: {}".format((result.stderr or result.stdout).strip()))
        task.workspace = str(workspace)
        h.save_state()
        return workspace

    def collect_workspace_changes(self, workspace: Path, scope: Optional[List[str]]) -> Tuple[List[str], str, str]:
        """Stage a task worktree and return its files, diff, and binary patch against its base."""
        h = self._host
        add = h._git("add", "-A", cwd=workspace)
        if add.returncode:
            return [], "", ""
        h._reject_unsafe_symlinks_staged(workspace)
        pathspec = [":(literal)" + path for path in scope if path] if scope else ["."]
        if not pathspec:
            pathspec = ["."]
        files = h._git("diff", "--cached", "--name-only", "--relative", "HEAD", "--", *pathspec, cwd=workspace).stdout.splitlines()
        stat = h._git("diff", "--cached", "--stat", "--relative", "HEAD", "--", *pathspec, cwd=workspace).stdout
        diff = h._git("diff", "--cached", "--relative", "HEAD", "--", *pathspec, cwd=workspace).stdout
        patch = h._git("diff", "--cached", "--binary", "HEAD", "--", *pathspec, cwd=workspace).stdout
        if len(diff) > MAX_DIFF_CHARS:
            diff = diff[:MAX_DIFF_CHARS] + f"\n... (diff truncated, {len(diff)} chars total - read the files directly for more)"
        return [f for f in files if f.strip()], f"{stat.strip()}\n\n{diff}".strip(), patch

    def checkpoint_workspace(self, task: Task, workspace: Path, scope: Optional[List[str]], label: str = "") -> str:
        """Apply the reviewed task patch to the main tree and checkpoint it there."""
        h = self._host
        _files, _diff, patch = h._collect_workspace_changes(workspace, scope)
        if not patch:
            return ""
        with h.git_lock:
            applied = h._git("apply", "--index", "--binary", "-", stdin=patch)
            if applied.returncode:
                raise RuntimeError("could not merge task worktree changes: {}".format((applied.stderr or applied.stdout).strip()))
            return h.checkpoint(task, scope, label)

    def remove_task_workspace(self, task: Task) -> None:
        """Remove a task's detached Git worktree once its changes have landed."""
        h = self._host
        if not task.workspace:
            return
        wt_root = h.state_dir / "worktrees"
        if not security.is_within(wt_root, task.workspace, reject_symlinks=True):
            task.workspace = ""
            h.save_state()
            return
        with h.git_lock:
            result = h._git("worktree", "remove", "--force", task.workspace)
        if result.returncode == 0:
            task.workspace = ""
            h.save_state()

    def checkpoint(self, task: Task, scope: Optional[List[str]], label: str = "") -> str:
        """Create a scoped Git checkpoint commit for the completed task."""
        h = self._host
        if not h.git:
            return ""
        with h.git_lock:
            files = h._changed_files(scope)
            if not files:
                return ""
            msg = f"{task.id}: {task.title} [{task.agent_used}]{(' ' + label) if label else ''}\n\nOmniCLI team checkpoint."
            res = h._git(*h._git_ident, "commit", "-q", "-m", msg, "--pathspec-from-file=-", stdin="\n".join(files) + "\n")
            if res.returncode != 0:
                h.say(f"{BADGE_WARN} checkpoint for {task.id} failed: {res.stderr.strip()[:200]}")
                return ""
            return h._git("rev-parse", "--short", "HEAD").stdout.strip()
