"""M6 tests for ExecutionContext, DAG scheduler edge cases, and ExecutionEngine fallbacks."""

from __future__ import annotations

import atexit
import contextlib
import io
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest import mock

if "OMNICLI_HOME" not in os.environ:
    _INIT_HOME = tempfile.mkdtemp(prefix="omnicli-cde-init-")
    os.environ["OMNICLI_HOME"] = _INIT_HOME
    atexit.register(shutil.rmtree, _INIT_HOME, ignore_errors=True)

from omnicli import context, dag, engine, models, runtime_proc, security


class TestContextSemantics(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="omnicli-m6-ctx-"))
        self.proj = self.tmp / "proj"
        self.proj.mkdir()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_render_argv_and_shell_with_env_injection_guards(self):
        ctx = context.ExecutionContext(working_dir=self.proj)
        ctx.register_step_result(models.StepResult(
            step_id="s1", exit_code=0, stdout="a b; $(touch pwn)\nline2", stderr="", duration_sec=0.1, success=True,
        ))
        argv = ctx.render_argv("echo {prev}")
        self.assertEqual(argv, ["echo", "a b; $(touch pwn)\nline2"])
        self.assertIsNone(ctx.render_argv("echo a\nb"))
        self.assertIsNone(ctx.render_argv("cd sub"))
        self.assertIsNone(ctx.render_argv("FOO=bar cmd"))
        self.assertIsNone(ctx.render_argv("echo 'unclosed"))

        # Quoted states in render_shell_with_env
        cmd_unquoted, env0 = ctx.render_shell_with_env("echo {prev}")
        self.assertIn('"${_OMNICLI_TPL_0}"', cmd_unquoted)
        self.assertIn("$(touch pwn)", env0["_OMNICLI_TPL_0"])

        cmd_sq, env1 = ctx.render_shell_with_env("echo 'x \" {prev}'")
        self.assertIn("'\"${_OMNICLI_TPL_0}\"'", cmd_sq)
        self.assertEqual(env1["_OMNICLI_TPL_0"], env0["_OMNICLI_TPL_0"])

        cmd_dq, _ = ctx.render_shell_with_env('echo "a \\" {prev}"')
        self.assertIn("${_OMNICLI_TPL_0}", cmd_dq)

        # Single quotes + metacharacters in payload execute safely via env-bound vars; backslash preserves literal brace
        esc_cmd, esc_env = ctx.render_shell_with_env(r"echo \{prev\}")
        self.assertEqual(esc_cmd, r"echo \{prev\}")
        self.assertEqual(esc_env, {})

        payload = "a'b\"$(touch escaped_pwn)"
        ctx.register_step_result(models.StepResult(
            step_id="s2", exit_code=0, stdout=payload, stderr="", duration_sec=0.1, success=True,
        ))
        sh_cmd, sh_env = ctx.render_shell_with_env("printf '%s' '{prev}'")
        run_env = security.filtered_env(allow_fake_env=False)
        run_env.update(sh_env)
        res = runtime_proc.run_monitored(["/bin/sh", "-c", sh_cmd], cwd=self.proj, env=run_env)
        self.assertEqual(res.stdout, payload)
        self.assertFalse((self.proj / "escaped_pwn").exists())

    def test_expressions_json_falsy_env_filtering_and_conditions(self):
        ctx = context.ExecutionContext(working_dir=self.proj, variables={"project_name": "Demo", "k": "v"})
        ctx.set_var("num", 42)
        self.assertEqual(ctx.get_var("num"), 42)
        ctx.register_step_result(models.StepResult(
            step_id="j1",
            exit_code=0,
            stdout='{"ok": false, "n": 0, "a": 5}',
            stderr="err",
            duration_sec=0.2,
            success=True,
            output_file="/tmp/out.txt",
        ))
        ctx.register_step_result(models.StepResult(
            step_id="j2",
            exit_code=0,
            stdout="first line\nsecond line",
            stderr="",
            duration_sec=0.1,
            success=True,
        ))
        # Empty prev_step_id bypasses last_step_id cleanly
        self.assertEqual(ctx.render_template("{prev}", prev_step_id=""), "")
        self.assertEqual(
            ctx.render_template(
                "{{project.name}}|{{var.k}}|{{num}}|{{steps.j1.json.ok}}|{{steps.j1.json.n}}|{{steps.j1.json.a.b}}|{{steps.j1.exit_code}}|{{steps.j1.success}}|{{steps.j1.file}}|{{steps.j2.line0}}"
            ),
            "Demo|v|42|False|0||0|True|/tmp/out.txt|first line",
        )
        self.assertEqual(ctx.render_template("{{missing_bare}}"), "{{missing_bare}}")
        with mock.patch.dict(os.environ, {"AWS_SECRET_ACCESS_KEY": "secret-val"}):
            self.assertEqual(ctx.render_template("{{env.AWS_SECRET_ACCESS_KEY}}"), "")

        (self.proj / "sub").mkdir()
        (self.proj / "f.txt").write_text("hi", encoding="utf-8")
        self.assertTrue(ctx.evaluate_condition("dir_exists('.')"))
        self.assertTrue(ctx.evaluate_condition("dir_exists('sub')"))
        self.assertFalse(ctx.evaluate_condition("file_exists('.')"))
        self.assertTrue(ctx.evaluate_condition("file_exists('f.txt')"))
        self.assertTrue(ctx.evaluate_condition("step_succeeded('j1')"))
        self.assertFalse(ctx.evaluate_condition("not step_succeeded('j1')"))
        self.assertFalse(ctx.evaluate_condition("not unknown_fn('x')"))


class TestDAGAndEngineEdgeCases(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="omnicli-m6-eng-"))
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

    def test_dag_dedup_cycle_ids_layers_exceptions_and_allow_failure(self):
        with self.assertRaises(dag.DAGError):
            dag.validate_and_build([models.Step(id="   ", name="Blank", cli="echo", command="echo")])

        # Duplicate dependencies deduplicated -> single prev id cleanly
        steps = [
            models.Step(id="a", name="A", cli="echo", command="echo a"),
            models.Step(id="b", name="B", cli="echo", command="echo {prev}", depends_on=["a", "a"]),
            models.Step(id="c", name="C", cli="echo", command="echo c", depends_on=["a"]),
            models.Step(id="e", name="E", cli="echo", command="echo e", depends_on=["c"]),
            models.Step(id="d", name="D", cli="echo", command="echo d", depends_on=["b", "e"]),
        ]
        plan = dag.validate_and_build(steps)
        self.assertEqual(plan.deps["b"], ["a"])
        self.assertEqual(dag.resolve_prev_for_step(steps[1], parallel=True, seq_last_executed=None), "a")
        self.assertEqual(len(plan.layers), 4)
        self.assertIn("d", [s.id for s in plan.layers[3]])
        self.assertEqual(dag.resolve_prev_for_step(steps[0], parallel=True, seq_last_executed="x"), "")

        # Cycle reporting excludes upstream non-cycle root
        with self.assertRaises(dag.DAGError) as cyc:
            dag.validate_and_build([
                models.Step(id="root", name="R", cli="echo", command="echo"),
                models.Step(id="c1", name="C1", cli="echo", command="echo", depends_on=["root", "c2"]),
                models.Step(id="c2", name="C2", cli="echo", command="echo", depends_on=["c1"]),
            ])
        self.assertEqual(set(cyc.exception.cycle_ids), {"c1", "c2"})

        # Sequential exception unwind + abort skips remaining nodes & invokes cancel_token
        seq_steps = [
            models.Step(id="s1", name="S1", cli="echo", command="echo 1"),
            models.Step(id="s2", name="S2", cli="echo", command="echo 2", depends_on=["s1"]),
            models.Step(id="s3", name="S3", cli="echo", command="echo 3"),
        ]
        seq_plan = dag.validate_and_build(seq_steps)
        skipped = []
        tok = runtime_proc.CancelToken()

        def boom_seq(st, _i, _t, _p):
            if st.id == "s1":
                raise RuntimeError("boom-seq")
            raise AssertionError("should not run s2 or s3 after abort")

        res_seq, ok_seq = dag.run_dag(
            seq_plan, boom_seq, parallel=False, on_failure="abort", cancel_token=tok, on_skip=skipped.append,
        )
        tok.close()
        self.assertFalse(ok_seq)
        self.assertTrue(tok.cancelled)
        self.assertEqual(res_seq["s1"].error_message, "boom-seq")
        self.assertTrue(res_seq["s2"].skipped)
        self.assertTrue(res_seq["s3"].skipped)

        # Parallel allow_failure=True succeeds overall; max_workers=1 abort drains ready queue
        par_allow = dag.validate_and_build([
            models.Step(id="soft", name="Soft", cli="echo", command="echo", allow_failure=True),
            models.Step(id="child", name="Child", cli="echo", command="echo", depends_on=["soft"]),
        ])
        res_allow, ok_allow = dag.run_dag(
            par_allow,
            lambda st, _i, _t, _p: models.StepResult(st.id, 1 if st.id == "soft" else 0, "", "", 0.0, st.id != "soft"),
            parallel=True,
        )
        self.assertTrue(ok_allow)
        self.assertTrue(res_allow["child"].success)

        drain_plan = dag.validate_and_build([
            models.Step(id="r1", name="R1", cli="echo", command="echo"),
            models.Step(id="r2", name="R2", cli="echo", command="echo"),
            models.Step(id="r3", name="R3", cli="echo", command="echo"),
        ])
        drain_res, ok_drain = dag.run_dag(
            drain_plan,
            lambda st, _i, _t, _p: (_ for _ in ()).throw(RuntimeError("boom-par")),
            parallel=True,
            max_workers=1,
            on_failure="abort",
        )
        self.assertFalse(ok_drain)
        self.assertTrue(drain_res["r2"].skipped and drain_res["r3"].skipped)

    def test_engine_guards_fallback_timeouts_alt_cli_and_symlink_stdout(self):
        eng = engine.ExecutionEngine(verbose=False)

        # validate_pipeline branches
        v_empty = models.Pipeline("empty", steps=[models.Step(id="s1", name="S1", cli="", command="")])
        ok_empty, errs_empty = eng.validate_pipeline(v_empty)
        self.assertFalse(ok_empty)
        self.assertTrue(errs_empty)

        v_local = models.Pipeline("loc", steps=[models.Step(id="s1", name="S1", cli="", command="./local_bin")])
        ok_loc, _ = eng.validate_pipeline(v_local)
        self.assertTrue(ok_loc)

        # Null byte in step.cwd fails closed
        with self.assertRaises(security.SecurityError):
            eng.execute_step(
                models.Step(id="cwd", name="CWD", cli="echo", command="echo hi", cwd="/tmp/bad\x00dir"),
                context.ExecutionContext(working_dir=self.proj),
            )

        # Relative-only step.env PATH is discarded so real system PATH stays valid
        p_path = models.Pipeline(
            name="path-keep",
            steps=[models.Step(
                id="p1",
                name="Path",
                cli=sys.executable,
                command=f"{sys.executable} -c \"import os; print(os.environ.get('PATH', ''))\"",
                env={"PATH": "./rel:../up"},
            )],
        )
        res_path = eng.run(p_path, working_dir=str(self.proj))
        self.assertTrue(res_path.success)
        self.assertTrue(res_path.step_results["p1"].stdout.strip())

        # Timeout step with fallback_command does NOT run fallback_command
        to_pipe = models.Pipeline(
            name="no-fb-on-timeout",
            steps=[models.Step(
                id="t1",
                name="Slow",
                cli=sys.executable,
                command=f"{sys.executable} -c \"import time; time.sleep(5)\"",
                timeout_sec=0.3,
                fallback_command="echo FALLBACK_RAN",
            )],
        )
        res_to = eng.run(to_pipe, working_dir=str(self.proj))
        self.assertFalse(res_to.success)
        self.assertEqual(res_to.step_results["t1"].exit_code, 124)
        self.assertNotIn("FALLBACK_RAN", res_to.step_results["t1"].stdout)

        # Spawn error (/nonexistent/bin) does NOT trigger fallback_command even when command reaches Popen
        spawn_pipe = models.Pipeline(
            name="spawn-err",
            steps=[models.Step(
                id="sp",
                name="SpawnErr",
                cli="/nonexistent/bin/m6_missing",
                command="/nonexistent/bin/m6_missing arg",
                fallback_command="echo SHOULD_NOT_RUN",
            )],
        )
        with mock.patch.object(eng.scanner, "is_available", return_value=True):
            res_sp = eng.run(spawn_pipe, working_dir=str(self.proj))
        self.assertFalse(res_sp.success)
        self.assertEqual(res_sp.step_results["sp"].exit_code, 126)
        self.assertNotIn("SHOULD_NOT_RUN", res_sp.step_results["sp"].stdout)

        # Fallback timeout triggers exit 124 cleanly
        fb_to_pipe = models.Pipeline(
            name="fb-timeout",
            steps=[models.Step(
                id="f1",
                name="FailThenSlow",
                cli=sys.executable,
                command=f"{sys.executable} -c \"import sys; sys.exit(1)\"",
                timeout_sec=0.35,
                fallback_command=f"{sys.executable} -c \"import time; time.sleep(5)\"",
            )],
        )
        res_fb_to = eng.run(fb_to_pipe, working_dir=str(self.proj))
        self.assertEqual(res_fb_to.step_results["f1"].exit_code, 124)
        self.assertIn("timed out", res_fb_to.step_results["f1"].error_message.lower())

        # Conditional skip vs executed vs failed count accounting + find_alternative rewrite
        outside = self.tmp / "outside_stdout.txt"
        outside.write_text("KEEP", encoding="utf-8")
        rdir = eng._run_scoped_dir("fixedrun")
        (rdir / "okstep.stdout").symlink_to(outside)
        saved = eng._save_step_output("okstep", "OVERWRITE", rdir)
        self.assertIsNone(saved)
        self.assertEqual(outside.read_text(encoding="utf-8"), "KEEP")

        cnt_pipe = models.Pipeline(
            name="counts",
            steps=[
                models.Step(id="s_ok", name="OK", cli=sys.executable, command=f"{sys.executable} -c \"print('ok')\""),
                models.Step(id="s_skip", name="Skip", cli="echo", command="echo never", condition="file_exists('nope.txt')"),
                models.Step(id="s_fail", name="Fail", cli=sys.executable, command=f"{sys.executable} -c \"import sys; sys.exit(2)\""),
            ],
            on_failure="continue",
        )
        res_cnt = eng.run(cnt_pipe, working_dir=str(self.proj))
        self.assertFalse(res_cnt.success)
        self.assertEqual((res_cnt.executed_count, res_cnt.failed_count, res_cnt.skipped_count), (1, 1, 1))

        # find_alternative warning + command head replacement + verbose summary coverage
        eng_v = engine.ExecutionEngine(verbose=True)
        alt_pipe = models.Pipeline(
            name="alt",
            steps=[
                models.Step(id="a1", name="Alt", cli="missing_pkg_mgr", command="missing_pkg_mgr --version"),
                models.Step(
                    id="a2",
                    name="AltFB",
                    cli="missing_pkg_mgr",
                    command="missing_pkg_mgr nope",
                    fallback_command=f"{sys.executable} -c \"print('fb_alt_ok')\"",
                ),
            ],
        )
        with contextlib.redirect_stdout(io.StringIO()), \
             mock.patch.object(eng_v.scanner, "is_available", side_effect=lambda c: c != "missing_pkg_mgr"), \
             mock.patch.object(eng_v.scanner, "find_alternative", side_effect=lambda c: sys.executable if c == "missing_pkg_mgr" else None):
            res_alt = eng_v.run(alt_pipe, working_dir=str(self.proj))
        self.assertTrue(res_alt.success)
        self.assertIn("fb_alt_ok", res_alt.step_results["a2"].stdout)

        # Dangerous step.env var (LD_PRELOAD, OMNICLI_*) ignored without entering child env
        safe_env_pipe = models.Pipeline(
            name="env-strip",
            steps=[models.Step(
                id="es",
                name="EnvStrip",
                cli=sys.executable,
                command=f"{sys.executable} -c \"import os; print('LD_PRELOAD' in os.environ, 'OMNICLI_BAD' in os.environ)\"",
                env={"LD_PRELOAD": "/tmp/evil.so", "OMNICLI_BAD": "1"},
            )],
        )
        res_es = eng.run(safe_env_pipe, working_dir=str(self.proj))
        self.assertEqual(res_es.step_results["es"].stdout.strip(), "False False")


if __name__ == "__main__":
    unittest.main()
