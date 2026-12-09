"""M6 resilience tests for conductor_execution scheduling, previews, red-team, and conductor_git worktrees."""

from __future__ import annotations

import atexit
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest
from unittest import mock

if "OMNICLI_HOME" not in os.environ:
    _INIT_HOME = tempfile.mkdtemp(prefix="omnicli-cr-init-")
    os.environ["OMNICLI_HOME"] = _INIT_HOME
    atexit.register(shutil.rmtree, _INIT_HOME, ignore_errors=True)

from omnicli import agents, ledger, security
from omnicli.conductor import Conductor, Task, TeamConfig
from omnicli.conductor_execution import (
    can_start,
    execute_pool,
    execute_task,
    execute_task_safe,
    heartbeat,
    run_red_team,
    run_verify_cmd,
)
from omnicli.conductor_git import uncommitted_paths


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        security.safe_git_argv(*args),
        cwd=str(cwd),
        env=security.safe_git_env(),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=True,
    )


class TestConductorExecutionResilience(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="omnicli-m6-exec-"))
        self.prev_home = os.environ.get("OMNICLI_HOME")
        os.environ["OMNICLI_HOME"] = str(self.tmp / "home")
        self.proj = self.tmp / "proj"
        self.proj.mkdir()

    def tearDown(self):
        if self.prev_home is None:
            os.environ.pop("OMNICLI_HOME", None)
        else:
            os.environ["OMNICLI_HOME"] = self.prev_home
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _make_conductor(self, **cfg_kw):
        defaults = dict(
            goal="Goal",
            project_dir=self.proj,
            lead="lead",
            workers=["w1", "w2"],
            use_git=False,
        )
        defaults.update(cfg_kw)
        specs = {
            "lead": {"name": "Lead", "vendor": "v_lead"},
            "w1": {"name": "W1", "vendor": "v1"},
            "w2": {"name": "W2", "vendor": "v2"},
        }
        health = {"lead": {"ok": True}, "w1": {"ok": True}, "w2": {"ok": True}}
        c = Conductor(TeamConfig(**defaults), specs=specs, health=health, verbose=False)
        c.lead = "lead"
        c.workers = list(defaults["workers"])
        c.healthy = ["lead"] + [w for w in c.workers if w != "human"]
        return c

    def test_pool_anti_starvation_budget_pause_and_safe_exception_unwind(self):
        c = self._make_conductor(jobs=2)
        t_scoped = Task("t1", "Scoped", "d", "w1", owns=["a.py"])
        t_excl = Task("t2", "Exclusive", "d", "w2", owns=[])
        t_other = Task("t3", "Other", "d", "w1", owns=["b.py"])
        self.assertTrue(can_start(t_scoped, []))
        self.assertFalse(can_start(t_excl, [t_scoped]))
        self.assertFalse(can_start(t_scoped, [t_excl]))

        # Anti-starvation: while t_scoped runs, pending exclusive t_excl prevents t_other from jumping ahead
        c_order = self._make_conductor(jobs=2)
        started = []
        s_a = Task("ta", "ScopedA", "d", "w1", owns=["a.py"])
        s_ex = Task("tb", "ExclB", "d", "w2", owns=[])
        s_c = Task("tc", "ScopedC", "d", "w1", owns=["b.py"])
        c_order.tasks = [s_a, s_ex, s_c]

        def rec_run(t):
            started.append(t.id)
            if t.id == "ta":
                time.sleep(0.05)
            t.status = "done"

        with mock.patch.object(c_order, "_run_task_safe", side_effect=rec_run):
            execute_pool(c_order)
        self.assertEqual(started, ["ta", "tb", "tc"])

        # Budget pause preserves remaining pending tasks (never marks skipped)
        c.tasks = [t_scoped, t_other]
        call_n = [0]

        def budget_hit():
            call_n[0] += 1
            return "call cap" if call_n[0] > 1 else ""

        c._budget_hit = budget_hit
        with mock.patch.object(c, "_run_task_safe", side_effect=lambda t: setattr(t, "status", "done")):
            execute_pool(c)
        self.assertEqual(t_scoped.status, "done")
        self.assertEqual(t_other.status, "pending")

        # Unreachable dep without budget marks task skipped; execute_task_safe catches exception cleanly
        c2 = self._make_conductor()
        t_bad = Task("t4", "Bad", "d", "w1", depends_on=["missing"])
        t_boom = Task("t5", "Boom", "d", "w1")
        c2.tasks = [t_boom]
        with mock.patch.object(c2, "_run_task", side_effect=RuntimeError("boom-task")):
            execute_task_safe(c2, t_boom)
        self.assertEqual(t_boom.status, "failed")
        self.assertIn("orchestrator error: boom-task", t_boom.review_note)

        # KeyboardInterrupt during execute_pool sets host.stopping and calls ag.kill_all
        c_int = self._make_conductor()
        c_int.tasks = [Task("ti", "Int", "d", "w1")]
        with mock.patch.object(c_int, "_run_task_safe", return_value=None), \
             mock.patch("omnicli.conductor_execution.concurrent.futures.wait", side_effect=KeyboardInterrupt()), \
             mock.patch("omnicli.conductor_execution.ag.kill_all") as kill_all_mock:
            with self.assertRaises(KeyboardInterrupt):
                execute_pool(c_int)
        self.assertTrue(c_int.stopping)
        self.assertTrue(kill_all_mock.called)

        c2.tasks = [t_bad]
        execute_pool(c2)
        self.assertEqual(t_bad.status, "skipped")

        # Heartbeat emits notice once per 60s silence
        now = time.time()
        c2.running["tx"] = {"agent": "w1", "start": now - 130, "last_out": now - 70, "last_beat": 0.0}
        says = []
        c2.say = says.append
        heartbeat(c2)
        self.assertEqual(len(says), 1)
        heartbeat(c2)
        self.assertEqual(len(says), 1)

    def test_budget_before_review_user_preview_human_skip_and_red_team(self):
        # 1. Budget hit before lead review: verify==0 & no cross_vendor -> done; cross_vendor -> pending
        c = self._make_conductor(review=True, cross_vendor_review=False, retries=1)
        t1 = Task("t1", "Work", "d", "w1", verify="pytest -q")

        def budget_none(*_a, **_kw):
            c.budget_reason = "budget hit"
            return None

        with mock.patch("omnicli.conductor_execution.ag.run_agent",
                        return_value=agents.AgentRun("w1", 0, "done", "", 0.1)), \
             mock.patch.object(c, "run_verify", return_value=(0, "1 passed", "")), \
             mock.patch.object(c, "ask_lead", side_effect=budget_none):
            execute_task(c, t1)
        self.assertEqual(t1.status, "done")
        self.assertIn("accepted on its verify result", t1.review_note)

        c2 = self._make_conductor(review=True, cross_vendor_review=True)
        t2 = Task("t2", "Work2", "d", "w1", verify="pytest -q")
        with mock.patch("omnicli.conductor_execution.ag.run_agent",
                        return_value=agents.AgentRun("w1", 0, "done", "", 0.1)), \
             mock.patch.object(c2, "run_verify", return_value=(0, "1 passed", "")), \
             mock.patch.object(c2, "ask_lead", side_effect=lambda *_a, **_kw: setattr(c2, "budget_reason", "cap") or None):
            execute_task(c2, t2)
        self.assertEqual(t2.status, "pending")
        self.assertEqual(t2.attempts[-1]["result"], "paused: budget reached before review")

        # 2. Approve tasks user preview: revise -> retry -> approve, and reject -> failed
        c3 = self._make_conductor(review=False, approve_tasks=True, retries=1)
        t3 = Task("t3", "Reject", "d", "w1")
        with mock.patch("omnicli.conductor_execution.ag.run_agent",
                        return_value=agents.AgentRun("w1", 0, "done", "", 0.1)), \
             mock.patch.object(c3, "approve_task_preview", side_effect=[("revise", "fix x"), ("reject", "bad")]):
            execute_task(c3, t3)
        self.assertEqual(t3.status, "failed")
        self.assertEqual(t3.attempts[0]["result"], "user requested revision")

        # 3. Human worker EOFError -> reassign to w1
        c4 = self._make_conductor(human_worker=True, workers=["w1", "human"], review=False)
        c4.input_fn = lambda _p: (_ for _ in ()).throw(EOFError())
        t4 = Task("t4", "HumanStep", "d", "human")
        with mock.patch("omnicli.conductor_execution.ag.run_agent",
                        return_value=agents.AgentRun("w1", 0, "backup did it", "", 0.1)):
            execute_task(c4, t4)
        self.assertEqual(t4.status, "done")
        self.assertEqual(t4.agent_used, "w1")

        # 4. red_team: skips when same vendor; records red_team attempt cleanly when different vendor exists
        c5 = self._make_conductor(red_team=True)
        t5 = Task("t5", "RT", "d", "w1")
        with mock.patch("omnicli.conductor_execution.ag.run_agent",
                        return_value=agents.AgentRun("w2", 1, "", "err", 0.2)):
            run_red_team(c5, t5, "w1", self.proj)
        self.assertEqual(t5.attempts[-1]["role"], "red_team")
        self.assertIn("unavailable", t5.attempts[-1]["result"])

        # When only same-vendor peers exist, red_team skips cleanly
        t5_same = Task("t5s", "RTSame", "d", "w1")
        c5.specs["w2"]["vendor"] = "v1"
        c5.specs["lead"]["vendor"] = "v1"
        run_red_team(c5, t5_same, "w1", self.proj)
        self.assertEqual(t5_same.attempts, [])

        # ask_lead_request: fallback to second healthy lead + validate() retry + _lead_model="default"
        from omnicli.conductor_execution import ask_lead_request
        c6 = self._make_conductor()
        c6.specs["lead"]["_model"] = "w-mod"
        c6.specs["lead"]["_effort"] = "high"
        c6.specs["lead"]["_lead_model"] = "default"
        seen_specs = []

        def lead_run(spec, prompt, mode, cwd, timeout=60, log_path=None, meta=None):
            seen_specs.append((spec.get("name"), spec.get("_model"), spec.get("_effort"), prompt))
            if spec["name"] == "Lead":
                return agents.AgentRun("lead", 0, '{"tasks": []}', "", 0.1)
            return agents.AgentRun("w1", 0, '{"tasks": [{"id": "t1"}]}', "", 0.1)

        with mock.patch("omnicli.conductor_execution.ag.run_agent", side_effect=lead_run):
            out = ask_lead_request(c6, "plan", "Plan it", "tasks", validate=lambda d: "need task" if not d.get("tasks") else "")
        self.assertEqual(out, {"tasks": [{"id": "t1"}]})
        self.assertIsNone(seen_specs[0][2])  # _lead_model="default" strips worker _effort safely
        self.assertIn("need task", seen_specs[1][3])  # validation error propagated on retry

        # Conductor state load_state, _stop_for_budget, _ask_yes_no EOF, and result_summary
        c6.tasks = [Task("tx", "X", "d", "w1")]
        c6.tasks[0].status = "running"
        self.assertEqual(c6._stop_for_budget(), 3)
        self.assertEqual(c6.phase, "stopped")
        c6.input_fn = lambda _p: (_ for _ in ()).throw(EOFError())
        self.assertFalse(c6._ask_yes_no("Proceed?"))
        c6.tasks[0].status = "running"
        c6.save_state()
        c_reload = self._make_conductor()
        self.assertTrue(c_reload.load_state())
        self.assertEqual(c_reload.tasks[0].status, "pending")
        self.assertEqual(c_reload.result_summary(0)["phase"], "stopped")

        # 5. run_verify_cmd handles blocked & OSError exception safely
        with mock.patch("omnicli.safecmd.run_verify_command", side_effect=OSError("no exec")):
            rc_ver = run_verify_cmd(c5, Task("tv", "V", "d", "w1", verify="pytest"))
        self.assertIsNotNone(rc_ver)
        self.assertEqual(rc_ver[0], 1)


class TestConductorGitResilience(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="omnicli-m6-git-"))
        self.prev_home = os.environ.get("OMNICLI_HOME")
        os.environ["OMNICLI_HOME"] = str(self.tmp / "home")
        self.proj = self.tmp / "proj"
        self.proj.mkdir()

    def tearDown(self):
        if self.prev_home is None:
            os.environ.pop("OMNICLI_HOME", None)
        else:
            os.environ["OMNICLI_HOME"] = self.prev_home
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _host(self, **cfg_kw):
        cfg = TeamConfig(goal="Git", project_dir=self.proj, lead="w1", workers=["w1"], **cfg_kw)
        c = Conductor(cfg, specs={"w1": {"name": "W1"}}, health={"w1": {"ok": True}}, verbose=False)
        c.lead = "w1"
        c.workers = ["w1"]
        return c

    def test_setup_git_symlink_exclude_and_interactive_refusal_cleanup(self):
        # Case A: Non-git dir with dirty file, user refuses baseline -> newly made .git deleted
        (self.proj / "app.py").write_text("x = 1\n", encoding="utf-8")
        c = self._host(auto_approve=False)
        c.input_fn = lambda _p: "n"
        c._git_mgr.setup_git()
        self.assertFalse(c.git)
        self.assertFalse((self.proj / ".git").exists())

        # Case B: Pre-existing repo + symlinked .git/info/exclude -> exclude target untouched & .git kept on refusal
        _git(self.proj, "init", "-q")
        (self.proj / "base.py").write_text("b = 1\n", encoding="utf-8")
        _git(self.proj, "add", "base.py")
        _git(self.proj, "-c", "user.name=T", "-c", "user.email=t@t", "commit", "-q", "-m", "init")
        outside = self.tmp / "keep.txt"
        outside.write_text("KEEP", encoding="utf-8")
        excl = self.proj / ".git" / "info" / "exclude"
        if excl.exists():
            excl.unlink()
        excl.symlink_to(outside)

        c2 = self._host(auto_approve=False)
        c2.input_fn = lambda _p: "n"
        c2._git_mgr.setup_git()
        self.assertEqual(outside.read_text(encoding="utf-8"), "KEEP")
        self.assertTrue((self.proj / ".git").is_dir())
        self.assertFalse(c2.git)

    def test_worktrees_traversal_guard_conflict_and_binary_merge(self):
        _git(self.proj, "init", "-q")
        (self.proj / "main.txt").write_text("v1\n", encoding="utf-8")
        _git(self.proj, "add", "main.txt")
        _git(self.proj, "-c", "user.name=T", "-c", "user.email=t@t", "commit", "-q", "-m", "init")

        c = self._host(use_worktrees=True, auto_approve=True)
        c._git_mgr.setup_git()
        self.assertTrue(c.git)

        # Tampered task.workspace pointing outside worktree root must NOT invoke git worktree remove
        outside_dir = self.tmp / "outside_dir"
        outside_dir.mkdir()
        tampered = Task("t1", "T1", "d", "w1", owns=["bin.dat", "main.txt"])
        tampered.workspace = str(outside_dir)
        c._git_mgr.remove_task_workspace(tampered)
        self.assertTrue(outside_dir.is_dir())
        self.assertEqual(tampered.workspace, "")

        # Valid worktree created, reused, merges binary payload safely
        ws = c._git_mgr.task_workspace(tampered)
        self.assertEqual(c._git_mgr.task_workspace(tampered), ws)
        self.assertEqual(c._git_mgr.checkpoint_workspace(tampered, ws, ["bin.dat"]), "")

        png_bytes = b"\x89PNG\r\n\x1a\n\x00\x01\xff"
        (ws / "bin.dat").write_bytes(png_bytes)
        tampered.agent_used = "w1"
        commit_sha = c._git_mgr.checkpoint_workspace(tampered, ws, ["bin.dat"])
        self.assertTrue(commit_sha)
        self.assertEqual((self.proj / "bin.dat").read_bytes(), png_bytes)

        # Merge conflict in apply fails loudly
        (self.proj / "main.txt").write_text("main-edit\n", encoding="utf-8")
        _git(self.proj, "add", "main.txt")
        _git(self.proj, "-c", "user.name=T", "-c", "user.email=t@t", "commit", "-q", "-m", "main edit")
        (ws / "main.txt").write_text("wt-edit\n", encoding="utf-8")
        with self.assertRaises(RuntimeError):
            c._git_mgr.checkpoint_workspace(tampered, ws, ["main.txt"])

        c._git_mgr.remove_task_workspace(tampered)
        self.assertEqual(tampered.workspace, "")

    def test_rename_porcelain_symlinks_fingerprints_and_diff_truncation(self):
        _git(self.proj, "init", "-q")
        (self.proj / "old.txt").write_text("hello\n", encoding="utf-8")
        (self.proj / "keep.txt").write_text("keep\n", encoding="utf-8")
        _git(self.proj, "add", ".")
        _git(self.proj, "-c", "user.name=T", "-c", "user.email=t@t", "commit", "-q", "-m", "init")

        _git(self.proj, "mv", "old.txt", "new.txt")
        uncomm = uncommitted_paths(self.proj)
        self.assertIn("new.txt", uncomm)
        self.assertIn("old.txt", uncomm)
        self.assertEqual(uncommitted_paths(self.proj, limit=0), [])
        _git(self.proj, "-c", "user.name=T", "-c", "user.email=t@t", "commit", "-q", "-m", "mv")

        # Internal relative symlink allowed; broken external symlink raises RuntimeError
        (self.proj / "alias.txt").symlink_to("keep.txt")
        _git(self.proj, "add", "alias.txt")
        c = self._host(auto_approve=True)
        c._git_mgr.setup_git()
        c._git_mgr.reject_unsafe_symlinks_staged(self.proj)
        (self.proj / "alias.txt").unlink()
        (self.proj / "alias.txt").symlink_to("../../../nonexistent_outside_target")
        _git(self.proj, "add", "alias.txt")
        with self.assertRaises(RuntimeError):
            c._git_mgr.reject_unsafe_symlinks_staged(self.proj)
        _git(self.proj, "reset", "-q", "HEAD", "alias.txt")
        (self.proj / "alias.txt").unlink()

        # >4MB file, nested-git dir (<dir>), deleted file in dirty_fingerprint
        (self.proj / "big.bin").write_bytes(b"X" * (4_100_000))
        (self.proj / "dir_dirty").mkdir()
        _git(self.proj / "dir_dirty", "init", "-q")
        (self.proj / "keep.txt").unlink()
        fp = c._git_mgr.dirty_fingerprint(self.proj)
        self.assertIn(":", fp["big.bin"])
        dir_val = next(v for k, v in fp.items() if k.rstrip("/") == "dir_dirty")
        self.assertEqual(dir_val, "<dir>")
        self.assertEqual(fp["keep.txt"], "<deleted>")
        self.assertEqual(c._git_mgr.changed_files(["never_existed.txt"]), [])

        # setup_git worktree protected_paths guards: (1) no HEAD refuses, (2) unknown new files refuse
        wt_proj = self.tmp / "wt_nohead"
        wt_proj.mkdir()
        _git(wt_proj, "init", "-q")
        (wt_proj / "user_edit.py").write_text("x=1\n", encoding="utf-8")
        c_wt = Conductor(
            TeamConfig(goal="WT", project_dir=wt_proj, lead="w1", workers=["w1"], use_worktrees=True),
            specs={"w1": {"name": "W1"}}, health={"w1": {"ok": True}}, verbose=False,
        )
        c_wt.protected_paths = ["user_edit.py"]
        c_wt._git_mgr.setup_git()
        self.assertFalse(c_wt.git)

        # With HEAD commit + unexpected file not in protected_paths + refresh_protected_paths
        _git(wt_proj, "add", "user_edit.py")
        _git(wt_proj, "-c", "user.name=T", "-c", "user.email=t@t", "commit", "-q", "-m", "init")
        (wt_proj / "user_edit.py").write_text("x=2\n", encoding="utf-8")
        (wt_proj / "surprise.py").write_text("y=1\n", encoding="utf-8")
        c_wt.protected_paths = ["user_edit.py"]
        c_wt._git_mgr.setup_git()
        self.assertFalse(c_wt.git)
        c_wt.tasks = [Task("t1", "T1", "d", "w1", owns=["surprise.py"])]
        conflicts = c_wt._refresh_protected_paths()
        self.assertTrue(conflicts)

        # Uncommitted symlink inside dirty_fingerprint + empty checkpoint returns ""
        (self.proj / "sym_dirty").symlink_to("huge.txt")
        fp2 = c._git_mgr.dirty_fingerprint(self.proj)
        self.assertEqual(fp2["sym_dirty"], "<symlink:huge.txt>")
        self.assertEqual(c._git_mgr.checkpoint(Task("t0", "Empty", "d", "w1"), ["no_such_dir/"]), "")

        # uncommitted_paths handles subprocess exception gracefully -> []
        with mock.patch("omnicli.conductor_git.subprocess.run", side_effect=OSError("no git")):
            self.assertEqual(uncommitted_paths(self.proj), [])

        # Large diff truncation
        (self.proj / "big.bin").unlink()
        (self.proj / "huge.txt").write_text(("abcdefghij" * 2500), encoding="utf-8")
        _files, diff = c._git_mgr.collect_changes(["huge.txt"])
        self.assertIn("diff truncated", diff)


if __name__ == "__main__":
    unittest.main()
