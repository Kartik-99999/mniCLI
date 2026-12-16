"""Reliability, concurrency, DAG scheduling, process lifecycle, and storage tests (M2)."""

import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ["OMNICLI_HOME"] = tempfile.mkdtemp(prefix="omnicli-rel-suite-")

from omnicli import agents, ai_ensemble, cli, context, dag, ledger, paths, profiles, runs, runtime_proc, safecmd, settings  # noqa: E402
from omnicli.conductor import Conductor, TeamConfig  # noqa: E402
from omnicli.engine import ExecutionEngine  # noqa: E402
from omnicli.models import Pipeline, Step  # noqa: E402
from omnicli.scanner import CliScanner  # noqa: E402


class RuntimeTestBase(unittest.TestCase):
    def setUp(self):
        self._old_home = os.environ.get("OMNICLI_HOME")
        self.tmp = Path(tempfile.mkdtemp(prefix="omnicli-rel-case-"))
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


class TestREL01ProcessLifecycleAndDeadlocks(RuntimeTestBase):
    def test_large_interleaved_stderr_and_stdout_no_deadlock(self):
        script = self.proj / "noisy.py"
        script.write_text(
            "import sys\n"
            "for i in range(600):\n"
            "    sys.stderr.write(('E' * 450) + '\\n')\n"
            "    sys.stdout.write(('O' * 450) + '\\n')\n"
            "sys.stdout.flush(); sys.stderr.flush()\n",
            encoding="utf-8",
        )
        res = runtime_proc.run_monitored(
            [sys.executable, str(script)],
            cwd=self.proj,
            env=dict(os.environ),
            timeout=10.0,
            max_output_bytes=600_000,
        )
        self.assertEqual(res.exit_code, 0)
        self.assertFalse(res.timed_out)
        self.assertGreaterEqual(len(res.stdout), 250_000)
        self.assertGreaterEqual(len(res.stderr), 250_000)

    def test_streaming_heartbeat_still_enforces_monotonic_timeout_and_reaps_pgid(self):
        child_pid_file = self.proj / "child.pid"
        # Emits a line every 0.1s while spawning a sleeping child in the same process group
        code = (
            "import os, subprocess, sys, time\n"
            f"p = subprocess.Popen([{sys.executable!r}, '-c', 'import time; time.sleep(30)'])\n"
            f"open({str(child_pid_file)!r}, 'w').write(str(p.pid))\n"
            "while True:\n"
            "    print('tick', flush=True)\n"
            "    time.sleep(0.1)\n"
        )
        t0 = time.monotonic()
        res = runtime_proc.run_monitored(
            [sys.executable, "-c", code],
            cwd=self.proj,
            env=dict(os.environ),
            timeout=0.9,
            grace=0.2,
        )
        elapsed = time.monotonic() - t0
        self.assertTrue(res.timed_out)
        self.assertEqual(res.exit_code, 124)
        self.assertLess(elapsed, 4.0)
        self.assertIn("tick", res.stdout)

        # Wait briefly and verify descendant child PID in process group was killed cleanly
        if child_pid_file.exists():
            child_pid = int(child_pid_file.read_text().strip())
            deadline = time.monotonic() + 2.0
            alive = True
            while time.monotonic() < deadline:
                try:
                    os.kill(child_pid, 0)
                    time.sleep(0.05)
                except ProcessLookupError:
                    alive = False
                    break
            self.assertFalse(alive, f"orphan descendant pid {child_pid} still alive after timeout killpg")

    def test_cancel_token_aborts_running_subprocess_promptly(self):
        with runtime_proc.CancelToken() as tok:
            def _cancel_soon():
                time.sleep(0.25)
                tok.cancel()

            th = threading.Thread(target=_cancel_soon, daemon=True)
            th.start()
            t0 = time.monotonic()
            res = runtime_proc.run_monitored(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                cwd=self.proj,
                env=dict(os.environ),
                timeout=30.0,
                cancel_token=tok,
                grace=0.2,
            )
            elapsed = time.monotonic() - t0
        self.assertTrue(res.cancelled)
        self.assertLess(elapsed, 2.5)

    def test_agents_run_agent_timeout_reaps_descendant_and_streams_logs(self):
        pid_file = self.proj / "agent_child.pid"
        spec = {
            "id": "fake_slow",
            "bin": sys.executable,
            "edit": [
                "-c",
                "import subprocess, sys, time; "
                f"p = subprocess.Popen([{sys.executable!r}, '-c', 'import time; time.sleep(30)']); "
                f"open({str(pid_file)!r}, 'w').write(str(p.pid)); "
                "print('started', flush=True); sys.stderr.write('errline\\n'); sys.stderr.flush(); "
                "time.sleep(30)",
            ],
        }
        log_path = self.tmp / "logs" / "t1.md"
        t0 = time.monotonic()
        r = agents.run_agent(spec, "hi", "edit", str(self.proj), timeout=0.9, log_path=log_path)
        elapsed = time.monotonic() - t0
        self.assertTrue(r.timed_out)
        self.assertLess(elapsed, 4.5)
        self.assertIn("started", log_path.read_text())
        self.assertIn("errline", log_path.with_suffix(".stderr.log").read_text())
        self.assertEqual(stat.S_IMODE(log_path.stat().st_mode) & 0o077, 0)
        self.assertEqual(stat.S_IMODE(log_path.with_suffix(".stderr.log").stat().st_mode) & 0o077, 0)
        if pid_file.exists():
            cpid = int(pid_file.read_text().strip())
            deadline = time.monotonic() + 2.0
            alive = True
            while time.monotonic() < deadline:
                try:
                    os.kill(cpid, 0)
                    time.sleep(0.05)
                except ProcessLookupError:
                    alive = False
                    break
            self.assertFalse(alive, f"orphan child {cpid} survived agent timeout")

    def test_concurrent_kill_all_race_and_shared_cancel_token_wakes_all(self):
        # 1. Shared CancelToken wakes multiple concurrent subprocesses promptly (<1s)
        with runtime_proc.CancelToken() as tok:
            results = []

            def _waiter():
                results.append(
                    runtime_proc.run_monitored(
                        [sys.executable, "-c", "import time; time.sleep(20)"],
                        cwd=self.proj,
                        env=dict(os.environ),
                        timeout=20.0,
                        cancel_token=tok,
                        grace=0.1,
                    )
                )

            threads = [threading.Thread(target=_waiter) for _ in range(3)]
            for th in threads:
                th.start()
            time.sleep(0.25)
            t0 = time.monotonic()
            tok.cancel()
            for th in threads:
                th.join(timeout=3.0)
            elapsed = time.monotonic() - t0
        self.assertEqual(len(results), 3)
        self.assertTrue(all(res.cancelled for res in results))
        self.assertLess(elapsed, 2.0)

        # 2. Hammer kill_all() while short-lived run_agent() calls exit & reap concurrently
        fast_spec = {"id": "fast", "bin": sys.executable, "edit": ["-c", "print('ok')"]}
        errs = []

        def _spawner():
            try:
                for _ in range(8):
                    agents.run_agent(fast_spec, "hi", "edit", str(self.proj), timeout=5.0)
            except Exception as ex:
                errs.append(ex)

        def _killer():
            try:
                for _ in range(12):
                    agents.kill_all()
                    time.sleep(0.01)
            except Exception as ex:
                errs.append(ex)

        s_threads = [threading.Thread(target=_spawner) for _ in range(2)] + [threading.Thread(target=_killer)]
        for th in s_threads:
            th.start()
        for th in s_threads:
            th.join(timeout=10.0)
        self.assertEqual(errs, [])
        self.assertEqual(agents._live_procs, {})


class TestREL02DAGValidationAndExecution(RuntimeTestBase):
    def test_cycles_missing_self_and_duplicate_deps_rejected_everywhere(self):
        bad_graphs = [
            ("cycle", [
                Step(id="a", name="A", cli="echo", command="echo a", depends_on=["b"]),
                Step(id="b", name="B", cli="echo", command="echo b", depends_on=["a"]),
            ]),
            ("self-dep", [
                Step(id="a", name="A", cli="echo", command="echo a", depends_on=["a"]),
            ]),
            ("missing-dep", [
                Step(id="a", name="A", cli="echo", command="echo a", depends_on=["ghost"]),
            ]),
            ("duplicate-id", [
                Step(id="a", name="A1", cli="echo", command="echo 1"),
                Step(id="a", name="A2", cli="echo", command="echo 2"),
            ]),
        ]
        engine = ExecutionEngine(verbose=False)
        for label, steps in bad_graphs:
            with self.assertRaises(dag.DAGError, msg=f"expected DAGError for {label}"):
                dag.validate_and_build(steps)
            with self.assertRaises(dag.DAGError, msg=f"expected layer DAGError for {label}"):
                engine._build_execution_layers(steps)
            for parallel in (False, True):
                res = engine.run(Pipeline(name=label, steps=steps, parallel=parallel), working_dir=str(self.proj))
                self.assertFalse(res.success, f"{label} parallel={parallel} unexpectedly succeeded")
                self.assertEqual(res.executed_count, 0)

    def test_sequential_mode_respects_forward_dependencies(self):
        out_log = self.proj / "order.txt"
        pipe = Pipeline(
            name="seq-topo",
            steps=[
                Step(id="second", name="Second", cli="python3",
                     command=f"python3 -c \"open({str(out_log)!r}, 'a').write('2\\n')\"", depends_on=["first"]),
                Step(id="first", name="First", cli="python3",
                     command=f"python3 -c \"open({str(out_log)!r}, 'a').write('1\\n')\""),
            ],
            parallel=False,
        )
        res = ExecutionEngine(verbose=False).run(pipe, working_dir=str(self.proj), parallel=False)
        self.assertTrue(res.success)
        self.assertEqual(out_log.read_text().splitlines(), ["1", "2"])

    def test_event_driven_parallel_and_transitive_skip_on_failure(self):
        # slow finishes after ~0.5s, fast1->fast2 shouldn't wait for slow across artificial layers
        events_file = self.proj / "events.log"
        slow_py = (
            "import time; time.sleep(0.5); "
            f"open({str(events_file)!r}, 'a').write('slow\\n')"
        )
        lock_py = (
            "import sys; "
            f"open({str(events_file)!r}, 'a').write(sys.argv[1] + '\\n')"
        )
        pipe = Pipeline(
            name="event-dag",
            steps=[
                Step(id="slow", name="Slow", cli="python3", command=f"python3 -c \"{slow_py}\""),
                Step(id="fast1", name="Fast1", cli="python3",
                     command=f"python3 -c \"{lock_py}\" fast1"),
                Step(id="fast2", name="Fast2", cli="python3",
                     command=f"python3 -c \"{lock_py}\" fast2", depends_on=["fast1"]),
                Step(id="merge", name="Merge", cli="python3",
                     command=f"python3 -c \"{lock_py}\" merge", depends_on=["fast2", "slow"]),
            ],
            parallel=True,
        )
        res = ExecutionEngine(verbose=False).run(pipe, working_dir=str(self.proj), parallel=True)
        self.assertTrue(res.success)
        self.assertEqual(res.executed_count, 4)
        order = events_file.read_text().splitlines()
        self.assertEqual(order, ["fast1", "fast2", "slow", "merge"])

        # Transitive skip with on_failure='continue': root_fail -> child -> grandchild + indep
        ran_child = self.proj / "child.ran"
        ran_grand = self.proj / "grand.ran"
        pipe2 = Pipeline(
            name="skip-cascade",
            on_failure="continue",
            parallel=True,
            steps=[
                Step(id="root_fail", name="Fail", cli="python3", command="python3 -c \"import sys; sys.exit(2)\""),
                Step(id="child", name="Child", cli="python3",
                     command=f"python3 -c \"open({str(ran_child)!r}, 'w').write('x')\"", depends_on=["root_fail"]),
                Step(id="grand", name="Grand", cli="python3",
                     command=f"python3 -c \"open({str(ran_grand)!r}, 'w').write('x')\"", depends_on=["child"]),
                Step(id="indep", name="Indep", cli="python3", command="python3 -c \"print('ok')\""),
            ],
        )
        res2 = ExecutionEngine(verbose=False).run(pipe2, working_dir=str(self.proj))
        self.assertFalse(res2.success)
        self.assertTrue(res2.step_results["child"].skipped)
        self.assertTrue(res2.step_results["grand"].skipped)
        self.assertFalse(ran_child.exists())
        self.assertFalse(ran_grand.exists())
        self.assertTrue(res2.step_results["indep"].success)

    def test_on_failure_abort_cancels_slow_parallel_sibling(self):
        pipe = Pipeline(
            name="abort-cancel",
            on_failure="abort",
            parallel=True,
            steps=[
                Step(id="boom", name="Boom", cli="python3", command="python3 -c \"import sys; sys.exit(1)\""),
                Step(id="sleeper", name="Sleep", cli="python3", command="python3 -c \"import time; time.sleep(20)\""),
            ],
        )
        t0 = time.monotonic()
        res = ExecutionEngine(verbose=False).run(pipe, working_dir=str(self.proj))
        elapsed = time.monotonic() - t0
        self.assertFalse(res.success)
        self.assertLess(elapsed, 3.5)


class TestREL03ContextAndPrevDisambiguation(RuntimeTestBase):
    def test_ambiguous_prev_fails_loudly_while_explicit_steps_work(self):
        pipe = Pipeline(
            name="fan-in",
            parallel=True,
            steps=[
                Step(id="a", name="A", cli="echo", command="echo alpha"),
                Step(id="b", name="B", cli="echo", command="echo beta"),
                Step(id="bad_join", name="BadJoin", cli="echo", command="echo {prev}", depends_on=["a", "b"]),
            ],
        )
        res = ExecutionEngine(verbose=False).run(pipe, working_dir=str(self.proj))
        self.assertFalse(res.success)
        self.assertIn("ambiguous", (res.step_results["bad_join"].error_message or "").lower())

        # Ambiguous {prev} in step.env or fallback_command also returns clean failed StepResult (no hang/crash)
        pipe_env_fb = Pipeline(
            name="fan-in-env-fb",
            parallel=True,
            on_failure="continue",
            steps=[
                Step(id="a", name="A", cli="echo", command="echo alpha"),
                Step(id="b", name="B", cli="echo", command="echo beta"),
                Step(id="env_bad", name="EnvBad", cli="echo", command="echo ok",
                     env={"P": "{prev}"}, depends_on=["a", "b"]),
                Step(id="fb_bad", name="FbBad", cli="python3",
                     command="python3 -c \"import sys; sys.exit(1)\"",
                     fallback_command="echo {prev}", depends_on=["a", "b"]),
            ],
        )
        res_ef = ExecutionEngine(verbose=False).run(pipe_env_fb, working_dir=str(self.proj))
        self.assertFalse(res_ef.success)
        self.assertIn("ambiguous", (res_ef.step_results["env_bad"].error_message or "").lower())
        self.assertIn("ambiguous", (res_ef.step_results["fb_bad"].error_message or "").lower())

        pipe_ok = Pipeline(
            name="explicit-join",
            parallel=True,
            steps=[
                Step(id="a", name="A", cli="echo", command="echo alpha"),
                Step(id="b", name="B", cli="echo", command="echo beta"),
                Step(id="ok_join", name="OkJoin", cli="echo",
                     command="echo {{steps.a.stdout_trimmed}}+{{steps.b.stdout_trimmed}}", depends_on=["a", "b"]),
            ],
        )
        res_ok = ExecutionEngine(verbose=False).run(pipe_ok, working_dir=str(self.proj))
        self.assertTrue(res_ok.success)
        self.assertEqual(res_ok.step_results["ok_join"].stdout.strip(), "alpha+beta")

        # Concurrent ExecutionContext reads/writes never raise
        ctx = context.ExecutionContext(working_dir=str(self.proj))
        errs = []

        def worker(idx: int):
            try:
                for j in range(30):
                    ctx.set_var(f"k{idx}", j)
                    ctx.render_template(f"{{{{var.k{idx}}}}}")
            except Exception as ex:
                errs.append(ex)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errs, [])


class TestREL04PipelineFailAndTimeoutNegation(RuntimeTestBase):
    def test_pipefail_and_timeout_negation(self):
        env = {"PATH": os.environ["PATH"], "HOME": os.environ["HOME"]}
        code, _out = safecmd.run_verify_command("false | true", self.proj, env=env, sandbox=False)
        self.assertNotEqual(code, 0)

        code2, _out2 = safecmd.run_verify_command("cat nonexistent.txt | sort", self.proj, env=env, sandbox=False)
        self.assertNotEqual(code2, 0)

        # Streaming SIGPIPE: upstream dies on SIGPIPE when downstream stops reading -> allowed exit 0
        (self.proj / "stream_big.py").write_text(
            "import signal, sys\nsignal.signal(signal.SIGPIPE, signal.SIG_DFL)\n"
            "for _ in range(50000):\n    sys.stdout.write('line\\n')\n",
            encoding="utf-8",
        )
        code3, _out3 = safecmd.run_verify_command(
            "python3 stream_big.py | head -n 1", self.proj, env=env, sandbox=False
        )
        self.assertEqual(code3, 0)

        # Leading `!` must NOT turn timed-out command into exit 0 (neither trust nor strict)
        t_code, t_out = safecmd.run_verify_command(
            f"! {sys.executable} -c \"import time; time.sleep(10)\"",
            self.proj, env=env, timeout=0.4, policy="trust", sandbox=False,
        )
        self.assertEqual(t_code, 124)
        self.assertIn("timed out", t_out)

        (self.proj / "spin.py").write_text("import time; time.sleep(10)\n", encoding="utf-8")
        s_code, s_out = safecmd.run_verify_command(
            "! python3 spin.py", self.proj, env=env, timeout=0.4, policy="strict", sandbox=False
        )
        self.assertEqual(s_code, 124)
        self.assertIn("timed out", s_out)


class TestREL05OutputCollisionsLockingAndCliToml(RuntimeTestBase):
    def test_run_scoped_outputs_prevent_cross_run_collisions(self):
        p1 = Pipeline(name="r1", steps=[Step(id="muse_audit", name="M", cli="echo", command="echo run_one_val")])
        p2 = Pipeline(name="r2", steps=[Step(id="muse_audit", name="M", cli="echo", command="echo run_two_val")])
        eng = ExecutionEngine(verbose=False)
        res1 = eng.run(p1, working_dir=str(self.proj))
        res2 = eng.run(p2, working_dir=str(self.proj))
        f1 = Path(res1.step_results["muse_audit"].output_file)
        f2 = Path(res2.step_results["muse_audit"].output_file)
        self.assertNotEqual(f1, f2)
        self.assertEqual(f1.read_text().strip(), "run_one_val")
        self.assertEqual(f2.read_text().strip(), "run_two_val")

        # ai_ensemble honors OMNICLI_RUN_DIR
        out_dir = self.proj / "ensemble_out"
        out_dir.mkdir()
        saved = os.environ.get("OMNICLI_RUN_DIR")
        os.environ["OMNICLI_RUN_DIR"] = str(f1.parent)
        try:
            ai_ensemble.synthesize(str(out_dir))
        finally:
            if saved is None:
                os.environ.pop("OMNICLI_RUN_DIR", None)
            else:
                os.environ["OMNICLI_RUN_DIR"] = saved
        self.assertIn("run_one_val", (out_dir / "AI_TRIO_REPORT.md").read_text())

    def test_concurrent_runs_and_settings_locked_updates(self):
        projs = [self.tmp / f"p{i}" for i in range(6)]
        for p in projs:
            (p / ".omnicli" / "team").mkdir(parents=True)
            (p / ".omnicli" / "team" / "state.json").write_text(json.dumps({"goal": "g", "tasks": []}))

        def reg(idx: int):
            runs.register_run({"dir": str(projs[idx]), "goal": f"g{idx}", "phase": "planned"})
            settings.set_value(f"models.a{idx}", f"m{idx}")

        threads = [threading.Thread(target=reg, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        listed = {r["dir"] for r in runs.list_runs()}
        for p in projs:
            self.assertIn(str(p.resolve()), listed)
        for i in range(6):
            self.assertEqual(settings.get(f"models.a{i}"), f"m{i}")

    def test_single_fallback_and_toml_pipeline_on_python39(self):
        counter_file = self.proj / "fallback_calls.txt"
        marker_pipe = Pipeline(
            name="fb-once",
            steps=[
                Step(
                    id="s1",
                    name="Missing CLI once",
                    cli="definitely_missing_cli_xyz",
                    command="definitely_missing_cli_xyz arg",
                    fallback_command=f"python3 -c \"import sys; open({str(counter_file)!r}, 'a').write('1\\n'); sys.exit(3)\"",
                )
            ],
        )
        finished: list = []
        eng = ExecutionEngine(verbose=False, on_step_finish=lambda r: finished.append(r))
        # Mock scanner to report definitely_missing_cli_xyz unavailable (fallback already allowed even in preflight)
        res = eng.run(marker_pipe, working_dir=str(self.proj))
        self.assertFalse(res.success)
        self.assertEqual(len(counter_file.read_text().splitlines()), 1)
        self.assertEqual(len(finished), 1)

        # TOML pipeline file execution + explicit Python 3.9 UTF-8/quoted-comma fallback verification
        toml_file = self.proj / "pipe.toml"
        toml_file.write_text(
            "# Sample pipeline\n"
            'name = "Café \\u2713"\n'
            'parallel = false\n'
            '[[steps]]\n'
            'id = "hello"\n'
            'name = "Greet"\n'
            'cli = "echo"\n'
            'command = "echo from_toml"\n'
            'env = {GREET = "hi, world", SAFE = "ok"}\n'
            'depends_on = []\n',
            encoding="utf-8",
        )
        with mock.patch.dict(sys.modules, {"tomllib": None, "tomli": None}):
            parsed = cli._load_toml(toml_file.read_text(encoding="utf-8"))
        self.assertEqual(parsed["name"], "Café ✓")
        self.assertEqual(parsed["steps"][0]["env"], {"GREET": "hi, world", "SAFE": "ok"})
        args = type("Args", (), {"file": str(toml_file), "dir": str(self.proj), "parallel": False})()
        rc = cli.handle_run(args, CliScanner())
        self.assertEqual(rc, 0)

    def test_conductor_lock_under_concurrent_quota_and_down_updates(self):
        c = Conductor(TeamConfig(goal="g", project_dir=self.proj, use_git=False), specs={}, health={}, verbose=False)
        c.workers = ["w1", "w2", "w3"]
        errs = []

        def hammer(idx: int):
            try:
                for _ in range(30):
                    c._mark_quota_capped(f"w{(idx % 3) + 1}", "cap", time.time() + 60)
                    c._usable("w1")
                    c._pick_worker([])
                    c._mark_down(f"w{((idx + 1) % 3) + 1}", "err")
            except Exception as ex:
                errs.append(ex)

        threads = [threading.Thread(target=hammer, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errs, [])


class TestREL06ValidationAndCorruptionQuarantine(RuntimeTestBase):
    def test_settings_choices_ranges_types_and_corrupt_quarantine(self):
        for bad_k, bad_v in [
            ("verify_policy", "evil_mode"),
            ("memory_scope", "universe"),
            ("jobs", "0"),
            ("jobs", "-3"),
            ("jobs", True),
            ("rounds", "0"),
            ("retries", "-1"),
            ("task_timeout", "0"),
            ("max_minutes", "-1"),
            ("max_minutes", "nan"),
        ]:
            with self.assertRaises(settings.SettingsError, msg=f"expected rejection for {bad_k}={bad_v!r}"):
                settings.set_value(bad_k, bad_v)

        self.assertEqual(settings.set_value("verify_policy", "TRUST"), "trust")
        self.assertEqual(settings.set_value("memory_scope", "Global"), "global")

        cfg = paths.settings_path()
        cfg.write_text("{corrupt json", encoding="utf-8")
        # Read-only load falls back cleanly without mutating the broken file yet
        loaded = settings.load()
        self.assertEqual(loaded["jobs"], 2)
        self.assertTrue(cfg.exists())
        # Programmatic write quarantines the corrupt file instead of silently erasing it
        settings.set_value("jobs", "4")
        self.assertEqual(settings.get("jobs"), 4)
        quarantined = list(cfg.parent.glob("config.json.corrupt-*"))
        self.assertEqual(len(quarantined), 1)
        self.assertEqual(stat.S_IMODE(quarantined[0].stat().st_mode) & 0o077, 0)
        self.assertEqual(quarantined[0].read_text(), "{corrupt json")

    def test_runs_and_ledger_resilient_to_malformed_json_and_types(self):
        rpath = paths.runs_registry_path()
        rpath.parent.mkdir(parents=True, exist_ok=True)
        rpath.write_text("{broken", encoding="utf-8")
        self.assertEqual(runs.list_runs(include_missing=True), [])
        runs.register_run({"dir": str(self.proj), "goal": "recover", "phase": "planned"})
        quarantined = list(rpath.parent.glob("runs.json.corrupt-*"))
        self.assertEqual(len(quarantined), 1)
        self.assertEqual(quarantined[0].read_text(), "{broken")

        # Malformed field types inside runs.json never crash list_runs()
        rpath.write_text(json.dumps({
            str(self.proj): {"dir": str(self.proj), "workers": "not-a-list", "pid": "NaN", "round": "bad"},
            "bad_entry": ["not", "a", "dict"],
        }))
        listed = runs.list_runs(include_missing=True)
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["workers"], [])
        self.assertEqual(listed[0]["pid"], 0)

        # Malformed quota_resets & ledger rows + outcomes/rankings never crash
        qpath = paths.quota_resets_path()
        qpath.write_text(json.dumps({"claude": {"reset_at": "not_a_float"}}))
        self.assertEqual(ledger.active_quota_resets(), {})
        summary = ledger.summarize([{"agent": "c", "ok": True, "duration_sec": "bad"}, "not_a_dict"])
        self.assertEqual(summary["c"]["calls"], 1)

        # Health cache tolerates non-dict corrupt file, run_agent never raises on symlink parent
        hpath = paths.health_cache_path()
        hpath.write_text(json.dumps(["not", "a", "dict"]))
        agents.mark_unhealthy("claude", "test")
        self.assertFalse(agents._load_health_cache()["claude"]["ok"])

        real_dir = self.tmp / "real_log_parent"
        real_dir.mkdir()
        sym_parent = self.tmp / "sym_log_parent"
        sym_parent.symlink_to(real_dir)
        run_res = agents.run_agent(
            {"id": "e", "bin": sys.executable, "edit": ["-c", "print(1)"]},
            "hi", "edit", str(self.proj), log_path=sym_parent / "out.md",
        )
        self.assertFalse(run_res.ok)

        # ledger task_outcomes & skill_rankings survive malformed rows cleanly
        opath = paths.skill_outcomes_path()
        opath.write_text(
            json.dumps({"agent": "c", "category": "backend", "run_dir": ["bad"], "round": "bad",
                        "revisions": "bad", "duration_sec": "bad", "ts": "bad"}) + "\n{corrupt\n"
        )
        self.assertEqual(len(ledger.skill_rankings(min_tasks=1)), 1)

        # profiles.apply is transactional and rolls back cleanly on invalid setting values
        settings.set_value("jobs", "3")
        ppath = paths.profiles_path()
        ppath.write_text(json.dumps({"bad_prof": {"jobs": 5, "verify_policy": "evil_choice"}}))
        with self.assertRaises(profiles.ProfileError):
            profiles.apply("bad_prof")
        self.assertEqual(settings.get("jobs"), 3)


if __name__ == "__main__":
    unittest.main()
