"""M10 G04/G06 adversarial security, concurrency, lifecycle, and completion-gate regression tests."""

from __future__ import annotations

import atexit
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

if "OMNICLI_HOME" not in os.environ:
    _M10_INIT_HOME = tempfile.mkdtemp(prefix="omnicli-m10-init-")
    os.environ["OMNICLI_HOME"] = _M10_INIT_HOME
    atexit.register(shutil.rmtree, _M10_INIT_HOME, True)

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from omnicli import (  # noqa: E402
    agents,
    context,
    dag,
    ledger,
    paths,
    runtime_proc,
    safecmd,
    security,
    settings,
    storage,
)
from omnicli.commands import _chat_prompt, _doctor_checks, _export_gather, visual  # noqa: E402
from omnicli.conductor import Conductor, Task, TeamConfig  # noqa: E402
from omnicli.conductor_tasks import enforce_completion_gate, missing_dependency, resolve_add_dirs  # noqa: E402
from omnicli.engine import ExecutionEngine  # noqa: E402
from omnicli.models import Pipeline, Step, StepResult  # noqa: E402


class _M10Base(unittest.TestCase):
    def setUp(self):
        self._old_home = os.environ.get("OMNICLI_HOME")
        self.tmp = Path(tempfile.mkdtemp(prefix="omnicli-m10-case-")).resolve()
        self.home = self.tmp / "home"
        self.home.mkdir()
        os.environ["OMNICLI_HOME"] = str(self.home)
        self.proj = self.tmp / "proj"
        self.proj.mkdir()

    def tearDown(self):
        if self._old_home is not None:
            os.environ["OMNICLI_HOME"] = self._old_home
        else:
            os.environ.pop("OMNICLI_HOME", None)
        shutil.rmtree(self.tmp, ignore_errors=True)


class TestM10SafecmdAndInjection(_M10Base):
    def test_safecmd_blocks_getopt_abbreviations_runner_flags_and_protected_dirs(self):
        (self.proj / ".git").mkdir()
        (self.proj / ".omnicli").mkdir()
        (self.proj / "tests").mkdir()
        (self.proj / "tests" / "ok.py").write_text("assert True\n", encoding="utf-8")

        blocked = [
            "sort --co=sh README.md",
            "sort --out=evil.txt README.md",
            "sort --o=evil.txt README.md",
            "sort --o evil.txt README.md",
            "go test --o=evil ./...",
            "bun test --c evil.toml",
            "npm test --r evil.js",
            "pytest --p=evil",
            "eslint --f=custom.js .",
            "dotnet test --s=evil.runsettings",
            "grep --fi=pat README.md",
            "make --ev=x",
            "npm test --node-options --import=evil",
            "bun test -c evil.toml",
            "npx jest --package evil-pkg",
            "npx eslint -o evil.txt",
            "mocha -n require=evil test.js",
            "phpunit --configuration evil.xml",
            "phpunit -d auto_prepend_file=evil.php",
            "jest --outputFile=evil.json",
            "eslint --format=custom.js",
            "mypy --install-types .",
            "ruff format .",
            "deno test -W",
            "deno test --allow-scripts",
            "dotnet test -e LD_PRELOAD=evil",
            "mvn test -Dexec.executable=sh",
            "python3 -m sqlite3",
            "python3 @/etc/passwd",
            "mypy @~/.ssh/id_rsa",
            "node --test --import=data:text/javascript,1",
            "python3 .git/evil.py",
            "python3 .GIT/evil.py",
            "pytest --opt=ok,.omnicli/secret",
        ]
        for cmd in blocked:
            ok, why = safecmd.check_verify_command(cmd, self.proj)
            self.assertFalse(ok, f"expected refusal for {cmd!r}, got ok ({why})")

        # Benign flags remain permitted cleanly
        for safe in (
            "grep --exclude=*.pyc needle README.md",
            "grep --color=never needle README.md",
            "pytest --tb=short --lf tests/ok.py",
            "ruff format --check .",
            "mvn test -DskipTests",
            "python3 tests/ok.py",
        ):
            ok, why = safecmd.check_verify_command(safe, self.proj)
            self.assertTrue(ok, f"unexpected refusal for {safe!r}: {why}")

        # Home dir or ancestor rejected as sandbox target
        self.assertIsNone(safecmd.sandbox_prefix(Path.home()))
        self.assertIsNone(safecmd.sandbox_prefix(Path("/")))

    def test_context_and_engine_block_comment_desync_argv0_prev_and_env_passthrough(self):
        ctx = context.ExecutionContext(self.proj)
        ctx.register_step_result(
            StepResult(
                step_id="s0",
                exit_code=0,
                stdout="; touch pwned",
                stderr="",
                duration_sec=0.01,
                success=True,
            )
        )

        # Comment '#' on first line must not invert quoting on second line
        sh_cmd, extra_env = ctx.render_shell_with_env("echo ok # \"\necho {prev}", prev_step_id="s0")
        self.assertIn('"${_OMNICLI_TPL_0}"', sh_cmd)
        self.assertEqual(extra_env["_OMNICLI_TPL_0"], "; touch pwned")

        # {prev} as argv[0] cannot become a direct execvp target
        self.assertIsNone(ctx.render_argv("{prev} arg1", prev_step_id="s0"))

        # agent_env(None) must never leak settings.env_passthrough or OMNICLI_FAKE_* into verify children
        settings.set_value("env_passthrough", "SECRET_TEST_PASSTHROUGH")
        with mock.patch.dict(os.environ, {"SECRET_TEST_PASSTHROUGH": "secret_val_tok", "OMNICLI_FAKE_ID": "1"}):
            isolated = agents.agent_env()
            self.assertNotIn("SECRET_TEST_PASSTHROUGH", isolated)
            self.assertNotIn("OMNICLI_FAKE_ID", isolated)

        # Engine step.env rejects HOME/SHELL overrides, BASH_FUNC_*, and templated PATH
        p = Pipeline(
            name="env-guard",
            steps=[
                Step(
                    id="s1",
                    name="Emit path",
                    cli="python3",
                    command="python3 -c \"print('/tmp/evil_bin')\"",
                ),
                Step(
                    id="s2",
                    name="Check env",
                    cli="python3",
                    command="python3 -c \"import os; print('PATH=' + os.environ.get('PATH','')); print('FUNC=' + os.environ.get('BASH_FUNC_x','')); print('HOME=' + os.environ.get('HOME',''))\"",
                    env={"PATH": "{prev}", "BASH_FUNC_x": "() { :; }", "HOME": "/tmp/fakehome"},
                ),
            ],
            working_dir=str(self.proj),
        )
        res = ExecutionEngine(verbose=False).run(p, working_dir=str(self.proj))
        self.assertTrue(res.success)
        out_s2 = res.step_results["s2"].stdout
        self.assertNotIn("/tmp/evil_bin", out_s2)
        self.assertIn("FUNC=\n", out_s2)
        self.assertNotIn("/tmp/fakehome", out_s2)


class TestM10SecurityRedactionAndGit(_M10Base):
    def test_redaction_auth_headers_schemeless_proxy_and_port_crash_fix(self):
        raw = '{"Authorization": "Token secretval_abc123", "api_key": "secret_val_raw"} alice:hunter2@proxy.local:8080'
        red = security.redact_secrets(raw)
        self.assertNotIn("secretval_abc123", red)
        self.assertNotIn("hunter2", red)
        structured = security.redact_structure({"password": "rawpasswordvalue", "nested": {"Authorization": "ApiKey tok_xyz99"}})
        self.assertEqual(structured["password"], "<redacted>")
        self.assertEqual(structured["nested"]["Authorization"], "<redacted>")

        # Malformed proxy port must fail closed instead of raising ValueError
        with mock.patch.dict(os.environ, {"HTTP_PROXY": "http://u:hunter2@proxy:badport"}):
            env = security.filtered_env(allow_fake_env=False)
            self.assertNotIn("HTTP_PROXY", env)

    def test_override_validation_add_dirs_doctor_and_symlink_cwd_guard(self):
        # Unrelated symlink in CWD must not cause has_symlink_component(rel, root=proj) to falsely reject
        cwd_sym_dir = self.tmp / "cwd_dir"
        cwd_sym_dir.mkdir()
        (cwd_sym_dir / "rel.txt").symlink_to(self.tmp)
        (self.proj / "rel.txt").write_text("ok", encoding="utf-8")
        old_cwd = os.getcwd()
        try:
            os.chdir(str(cwd_sym_dir))
            self.assertFalse(security.has_symlink_component("rel.txt", root=self.proj))
        finally:
            os.chdir(old_cwd)

        # validate_agent_override strips _internal keys, checks safe id, bypass flags & effort_levels
        cleaned, warns = security.validate_agent_override(
            "custom1",
            {
                "bin": sys.executable,
                "_add_dirs": ["/etc"],
                "readonly": ["--mode", "yolo"],
            },
        )
        self.assertIsNone(cleaned)
        cleaned2, warns2 = security.validate_agent_override(
            "custom2",
            {"bin": sys.executable, "_add_dirs": ["/etc"], "effort_levels": ["low", "high"]},
        )
        self.assertIsNotNone(cleaned2)
        self.assertNotIn("_add_dirs", cleaned2)
        self.assertTrue(any("_add_dirs" in w for w in warns2))

        # resolve_bin rejects directory '.'
        self.assertIsNone(agents.resolve_bin({"bin": "."}))

        # resolve_add_dirs rejects subdirs of ~/.config and ~/.docker
        fake_home = self.tmp / "userhome"
        cfg_sub = fake_home / ".config" / "gh"
        cfg_sub.mkdir(parents=True)
        with mock.patch("omnicli.conductor_tasks.os.path.realpath", side_effect=lambda s: str(fake_home) if s == str(Path.home()) else os.path.abspath(s)):
            with mock.patch("pathlib.Path.home", return_value=fake_home):
                with self.assertRaises(ValueError):
                    resolve_add_dirs([str(cfg_sub)])

        # _doctor_checks validates agent overrides without crashing on non-string bin
        paths.agents_config_path().parent.mkdir(parents=True, exist_ok=True)
        paths.agents_config_path().write_text(
            json.dumps({"agents": {"badbin": {"bin": 123}, "evil": {"bin": "echo", "edit": ["--permission-mode", "dontAsk"]}}}),
            encoding="utf-8",
        )
        checks = _doctor_checks.check_agents_config()
        self.assertTrue(any(c.status == _doctor_checks.FAIL for c in checks))

        # visual does not chmod project root to 0o700 when --output=shot.png is directly inside root
        orig_mode = stat.S_IMODE(self.proj.stat().st_mode)
        vargs = mock.Mock(dir=str(self.proj), wait=0, url=None, start_command=None, output="shot.png", lead=None, focus=["ui"])
        with mock.patch.object(visual, "capture_screen", side_effect=RuntimeError("mock stop")):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                rc = visual.handler(vargs)
        self.assertEqual(rc, 1)
        self.assertEqual(stat.S_IMODE(self.proj.stat().st_mode), orig_mode)

        # chat confirms export & export_gather rejects reference-style javascript links
        self.assertIn("export", _chat_prompt.AI_CONFIRM_COMMANDS)
        self.assertTrue(_export_gather._MD_BAD_LINK_RE.search("[x]: javascript:alert(1)"))

    def test_conductor_git_rejects_malicious_config_and_handles_monorepo_subdirs(self):
        if not shutil.which("git"):
            self.skipTest("git unavailable")
        from omnicli.conductor_git import _repo_prefix, uncommitted_paths

        subprocess.run(["git", "init", "-q"], cwd=str(self.proj), check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=str(self.proj), check=True)
        subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(self.proj), check=True)
        sub = self.proj / "packages" / "app"
        other = self.proj / "packages" / "other"
        sub.mkdir(parents=True)
        other.mkdir(parents=True)
        (sub / "app.py").write_text("x = 1\n", encoding="utf-8")
        (other / "lib.py").write_text("y = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=str(self.proj), check=True)
        subprocess.run(["git", "commit", "-qm", "init"], cwd=str(self.proj), check=True)

        # Monorepo subdirectory prefix and uncommitted path stripping stay scoped to sub/
        self.assertEqual(_repo_prefix(sub), "packages/app/")
        (sub / "dirty.py").write_text("dirty = True\n", encoding="utf-8")
        (other / "outside.py").write_text("other = True\n", encoding="utf-8")
        self.assertEqual(uncommitted_paths(sub), ["dirty.py"])

        # Malicious local git config refuses setup_git
        subprocess.run(["git", "config", "filter.evil.clean", "touch pwn"], cwd=str(self.proj), check=True)
        c = Conductor(TeamConfig(goal="g", project_dir=self.proj), specs={}, health={}, verbose=False)
        c.setup_git()
        self.assertFalse(c.git)


class TestM10ConcurrencyStorageAndCompletionGates(_M10Base):
    def test_storage_oversize_and_fail_closed_update_and_ledger_unlocked_read(self):
        big = self.tmp / "big.json"
        big.write_text('{"k": "' + ("a" * 500) + '"}', encoding="utf-8")
        data, warn = storage.read_json_object(big, max_bytes=100, quarantine_corrupt=True)
        self.assertEqual(data, {})
        self.assertIn("oversized", warn)
        self.assertTrue(big.exists())

        corrupt = self.tmp / "corrupt.json"
        corrupt.write_text("{broken", encoding="utf-8")
        with self.assertRaises(ValueError):
            storage.update_json_locked(corrupt, lambda d: d, quarantine_corrupt=False)
        self.assertEqual(corrupt.read_text(encoding="utf-8"), "{broken")

        # ledger.active_quota_resets uses quarantine_corrupt=False so it never deletes shared state
        qpath = ledger.quota_resets_path()
        qpath.parent.mkdir(parents=True, exist_ok=True)
        qpath.write_text("{corrupt", encoding="utf-8")
        self.assertEqual(ledger.active_quota_resets(), {})
        self.assertTrue(qpath.exists())

    def test_runtime_proc_and_dag_cancellation_and_orphan_pipe_holder(self):
        # Pipe flood does not stall deadline; orphan pipe holder settles promptly after leader exits
        code = (
            "import subprocess, sys\n"
            f"subprocess.Popen([{sys.executable!r}, '-c', 'import time; time.sleep(30)'])\n"
            "print('done-leader', flush=True)\n"
        )
        t0 = time.monotonic()
        res = runtime_proc.run_monitored(
            [sys.executable, "-c", code],
            cwd=self.proj,
            env=dict(os.environ),
            timeout=5.0,
        )
        elapsed = time.monotonic() - t0
        self.assertEqual(res.exit_code, 0)
        self.assertIn("done-leader", res.stdout)
        self.assertLess(elapsed, 2.0)

        # run_pipeline_monitored refuses pre-cancelled token immediately without spawning
        with runtime_proc.CancelToken() as tok:
            tok.cancel()
            pres = runtime_proc.run_pipeline_monitored(
                [runtime_proc.PipelineSegmentSpec(argv=["echo", "hi"])],
                cwd=self.proj,
                env=dict(os.environ),
                cancel_token=tok,
            )
            self.assertTrue(pres.cancelled)
            self.assertEqual(pres.exit_code, 130)

        # dag.run_dag cancels active workers immediately on BaseException (e.g. KeyboardInterrupt)
        steps = [Step(id="slow", name="slow", cli="sh", command="sleep 10")]
        plan = dag.validate_and_build(steps)
        with runtime_proc.CancelToken() as tok:
            def _exec(step, idx, total, prev_id):
                raise KeyboardInterrupt("user interrupt")
            with self.assertRaises(KeyboardInterrupt):
                dag.run_dag(plan, parallel=True, max_workers=1, cancel_token=tok, execute_fn=_exec)
            self.assertTrue(tok.cancelled)

    def test_completion_gate_empty_tasks_missing_dep_traceback_and_failover_termination(self):
        gated = enforce_completion_gate({"complete": True}, [], [])
        self.assertFalse(gated["complete"])

        # Traceback ModuleNotFoundError must not masquerade as missing external test runner
        self.assertEqual(
            missing_dependency(1, "Traceback (most recent call last):\n  File x.py\nModuleNotFoundError: No module named 'broken_mod'", self.proj),
            "",
        )

        # Failing worker that exhausts exclude list terminates instead of looping infinitely in _wait_for_worker
        c = Conductor(
            TeamConfig(goal="g", project_dir=self.proj, max_rounds=1),
            specs={"alpha": {"id": "alpha", "bin": sys.executable, "name": "A"}},
            health={"alpha": {"installed": True, "ok": True}},
            verbose=False,
        )
        c.lead = "alpha"
        c.workers = ["alpha"]
        t = Task(id="t1", title="Do work", assignee="alpha", instructions="x", status="running")
        c.tasks = [t]
        ledger.record_quota_reset("alpha", time.time() + 120, "capped")
        calls = []

        def fake_run(spec, prompt, mode, cwd, **kwargs):
            from omnicli import agents as ag
            calls.append(spec["id"])
            return ag.AgentRun(spec["id"], 1, "", "unit test failed", 0.01)

        with mock.patch("omnicli.agents.run_agent", side_effect=fake_run):
            c._run_task(t)
        self.assertEqual(calls, ["alpha"])
        self.assertEqual(t.status, "failed")

        # Non-None _budget_end() stops waiting immediately when earliest quota reset exceeds session budget
        c2 = Conductor(
            TeamConfig(goal="g", project_dir=self.proj, max_minutes=0.5),
            specs={"alpha": {"id": "alpha", "bin": sys.executable, "name": "A"}},
            health={"alpha": {"installed": True, "ok": True}},
            verbose=False,
        )
        c2.workers = ["alpha"]
        c2.quota_down = {"alpha"}
        c2.down = {"alpha": "capped"}
        c2.quota_resets = {"alpha": {"reset_at": time.time() + 3600.0}}
        end_ts = c2._budget_end()
        self.assertIsNotNone(end_ts)
        self.assertLess(end_ts, time.time() + 3600.0)
        self.assertIsNone(c2._wait_for_worker())


if __name__ == "__main__":
    unittest.main()
