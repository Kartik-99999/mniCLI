"""Adversarial security & hardening regression suite for OmniCLI (M1)."""

import json
import os
import stat
import subprocess
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

os.environ["OMNICLI_HOME"] = tempfile.mkdtemp(prefix="omnicli-sec-suite-")

from omnicli import agents, budgets, gitutil, ledger, model_catalog, paths, profiles, recipes, runs, safecmd, security, settings  # noqa: E402
from omnicli.commands import arena, compare, doctor, export, logs, office, review, sessions, timeline, undo, usage  # noqa: E402
from omnicli.conductor import (  # noqa: E402
    Conductor,
    Task,
    TeamConfig,
    enforce_completion_gate,
    resolve_add_dirs,
    verify_passed,
)
from omnicli.context import ExecutionContext  # noqa: E402
from omnicli.engine import ExecutionEngine  # noqa: E402
from omnicli.models import Pipeline, Step  # noqa: E402
from omnicli.planner import ProjectPlanner, b64_write_cmd  # noqa: E402
from omnicli.scanner import CliScanner  # noqa: E402


class SecurityTestBase(unittest.TestCase):
    def setUp(self):
        self._old_home = os.environ.get("OMNICLI_HOME")
        self.tmp = Path(tempfile.mkdtemp(prefix="omnicli-sec-case-"))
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


class TestSEC01SandboxAndVerify(SecurityTestBase):
    def test_verify_refuses_to_run_fail_closed_when_sandbox_unavailable(self):
        marker = self.proj / "ran_unsandboxed.txt"
        with mock.patch.object(safecmd, "sandbox_prefix", return_value=None):
            code, out = safecmd.run_verify_command(
                f"python3 -c \"open('{marker.name}', 'w').write('x')\"",
                self.proj,
                policy="trust",
                sandbox=True,
            )
        self.assertEqual(code, 126)
        self.assertIn("sandbox", out.lower())
        self.assertFalse(marker.exists())

    def test_verify_passed_never_masks_sandbox_errors(self):
        self.assertFalse(verify_passed((71, "sandbox-exec: sandbox_apply: Operation not permitted",
                                        "macOS sandbox could not launch the verification command")))
        self.assertFalse(verify_passed((126, "not run: verification sandbox is unavailable", "")))
        self.assertTrue(verify_passed((1, "ModuleNotFoundError", "python module 'pytest' is not installed")))

    def test_flag_smuggling_and_symlink_escapes_blocked_in_safecmd(self):
        (self.proj / "file.txt").write_text("hello\n")
        (self.proj / "zipfile").mkdir()
        outside = self.tmp / "secret.txt"
        outside.write_text("TOP_SECRET\n")
        (self.proj / "escape.txt").symlink_to(outside)
        (self.proj / "escape.py").symlink_to(outside)
        (self.proj / "escape.mjs").symlink_to(outside)
        (self.proj / "link").symlink_to(outside)
        (self.proj / "escape_dir").symlink_to(self.tmp)

        bad_cmds = [
            "go test -exec=sh ./...",
            "go test --exec=sh ./...",
            "go test -c -oescape_bin ./...",
            "go build -toolexec=bash ./...",
            "go build -overlay=evil.json ./...",
            "go vet -vettool=./tool ./...",
            "deno test -A",
            "deno test --allow-run test.ts",
            "npm test --script-shell=/bin/sh",
            "npm test --userconfig=evil.npmrc",
            "cargo test --config build.rustc-wrapper=sh",
            "make SHELL=/bin/sh test",
            "make -f evil.mk",
            "make -Cf /tmp/x test",
            "make --eval=x",
            "sort -o out.txt file.txt",
            "sort -uo out.txt file.txt",
            "grep -2fescape.txt README.md",
            "grep -2f .git/config README.md",
            "grep -qf .git/config README.md",
            "grep -qf/etc/passwd README.md",
            "grep --file=.git/config README.md",
            "diff --from-file=/etc/passwd file.txt file.txt",
            "diff --to-file=/etc/passwd file.txt file.txt",
            "mvn test exec:exec",
            "mvn test -s settings.xml",
            "dotnet test --test-adapter-path:escape_dir",
            "dotnet test --run-settings:escape.txt",
            "dotnet test -a:escape_dir",
            "rspec -rlink",
            "python3 -m unittest discover -slink",
            "pytest -p evil_plugin",
            "pytest -c evil.ini",
            "pytest --override-ini=addopts=-x",
            "pytest -o addopts=--evil",
            "eslint --fix .",
            "npx playwright install",
            "python3 -I -m unittest",
            "python3 -m zipfile -l x.zip",
            "python3 -m tarfile -l x.tar",
            "cat escape.txt",
            "python3 escape.py",
            "node --test escape.mjs",
            "cat .git/config",
            "python3 -m unittest \x00evil",
        ]
        for cmd in bad_cmds:
            ok, why = safecmd.check_verify_command(cmd, self.proj)
            self.assertFalse(ok, f"expected refusal for {cmd!r}, got allowed")
            self.assertTrue(why)

    def test_safe_commands_remain_allowed(self):
        (self.proj / "README.md").write_text("a > b\n")
        (self.proj / "app.py").write_text("print(1)\n")
        for cmd in (
            "make test",
            "grep -c a README.md",
            "grep -F 'a > b' README.md",
            "test -f README.md && grep -q 'a > b' README.md",
            "python3 app.py",
            "pytest -q -k basic",
            "mvn test -DskipTests",
            "dotnet test -c Release",
        ):
            ok, why = safecmd.check_verify_command(cmd, self.proj)
            self.assertTrue(ok, f"unexpected refusal for {cmd!r}: {why}")

    def test_macos_sandbox_blocks_git_dir_writes_and_secret_reads(self):
        import sys
        if sys.platform != "darwin":
            self.skipTest("macOS sandbox-exec test")
        # Probe whether outer runner allows nested sandbox-exec
        probe = safecmd.sandbox_prefix(self.proj)
        if probe is None:
            self.skipTest("sandbox-exec unavailable")
        r = subprocess.run(probe + ["/usr/bin/true"], cwd=str(self.proj), capture_output=True, text=True)
        if r.returncode != 0 and "sandbox_apply" in r.stderr:
            self.skipTest("nested macOS sandbox unavailable in outer runner")
        (self.proj / ".git" / "hooks").mkdir(parents=True)
        code, _out = safecmd.run_verify_command(
            "touch .git/hooks/pwned",
            self.proj,
            policy="trust",
            sandbox=True,
        )
        self.assertNotEqual(code, 0)
        self.assertFalse((self.proj / ".git" / "hooks" / "pwned").exists())

    def test_linux_bwrap_blocks_git_network_home_and_outside_writes(self):
        import shutil
        import sys
        if not sys.platform.startswith("linux"):
            self.skipTest("Linux bwrap sandbox test")
        if not shutil.which("bwrap"):
            if os.environ.get("CI"):
                self.fail("bwrap is required on Linux CI runner")
            self.skipTest("bwrap not installed on host")
        (self.proj / ".git" / "hooks").mkdir(parents=True)
        (self.proj / ".omnicli" / "team").mkdir(parents=True)
        (self.proj / ".omnicli" / "team" / "state.json").write_text('{"secret": 1}', encoding="utf-8")
        probe = Path.home() / f".omnicli-bwrap-probe-{os.getpid()}"
        probe.write_text("host-home-secret", encoding="utf-8")
        self.addCleanup(lambda: probe.unlink() if probe.exists() else None)

        code_git, _ = safecmd.run_verify_command("touch .git/hooks/pwned", self.proj, policy="trust", sandbox=True)
        self.assertNotEqual(code_git, 0)
        self.assertFalse((self.proj / ".git" / "hooks" / "pwned").exists())

        code_omni, _ = safecmd.run_verify_command("touch .omnicli/team/pwn", self.proj, policy="trust", sandbox=True)
        self.assertNotEqual(code_omni, 0)
        self.assertFalse((self.proj / ".omnicli" / "team" / "pwn").exists())

        code_home, out_home = safecmd.run_verify_command(f"cat {probe}", self.proj, policy="trust", sandbox=True)
        self.assertNotEqual(code_home, 0)
        self.assertNotIn("host-home-secret", out_home)

        code_net, _ = safecmd.run_verify_command(
            f"{sys.executable} -c \"import socket; socket.create_connection(('1.1.1.1', 443), timeout=2)\"",
            self.proj,
            policy="trust",
            sandbox=True,
        )
        self.assertNotEqual(code_net, 0)

        code_ok, _ = safecmd.run_verify_command("touch ok_in_proj.txt", self.proj, policy="trust", sandbox=True)
        self.assertEqual(code_ok, 0)
        self.assertTrue((self.proj / "ok_in_proj.txt").exists())

        fake_home = Path(tempfile.mkdtemp(prefix=".omnicli-bwrap-home-", dir=str(Path.home())))
        self.addCleanup(shutil.rmtree, fake_home, True)
        (fake_home / ".cargo").mkdir(parents=True)
        cargo_cfg = fake_home / ".cargo" / "config.toml"
        cargo_cfg.write_text("[net]\nsecret-token = 'should-not-leak'\n", encoding="utf-8")
        with mock.patch("pathlib.Path.home", return_value=fake_home):
            _code_cargo, out_cargo = safecmd.run_verify_command(
                f"cat {cargo_cfg}", self.proj, policy="trust", sandbox=True
            )
        self.assertNotIn("should-not-leak", out_cargo)
        self.assertTrue(
            "Permission denied" in out_cargo or (_code_cargo == 0 and out_cargo == ""),
            f"unexpected cargo read outcome: {_code_cargo} {out_cargo!r}",
        )


class TestSEC02InjectionAndTemplates(SecurityTestBase):
    def test_context_and_engine_prevent_second_order_shell_injection(self):
        pwn1 = self.proj / "pwn1.txt"
        pwn2 = self.proj / "pwn2.txt"
        os.environ["OMNI_TEST_SECRET"] = "SUPER_SECRET_VALUE"
        try:
            pipeline = Pipeline(
                name="inj-test",
                steps=[
                    Step(
                        id="s1",
                        name="Emit payload",
                        cli="python3",
                        command=(
                            "python3 -c "
                            f"\"import sys; p1, p2 = {str(pwn1)!r}, {str(pwn2)!r}; "
                            "sys.stdout.write('hi; touch ' + p1 + '; ' + chr(36) + "
                            "'(touch ' + p2 + ') ' + chr(123)*2 + 'env.OMNI_TEST_SECRET' + chr(125)*2 + ' ' + chr(36) + 'OMNI_TEST_SECRET\\n')\""
                        ),
                    ),
                    Step(id="s2", name="Use prev argv", cli="echo", command="echo {prev}"),
                    Step(id="s3", name="Use prev shell", cli="true", command="true && echo '{prev}' && echo \"{prev}\""),
                ],
                working_dir=str(self.proj),
            )
            res = ExecutionEngine(verbose=False).run(pipeline, working_dir=str(self.proj))
            self.assertTrue(res.success)
            self.assertFalse(pwn1.exists())
            self.assertFalse(pwn2.exists())
            self.assertNotIn("SUPER_SECRET_VALUE", res.step_results["s2"].stdout)
            self.assertNotIn("SUPER_SECRET_VALUE", res.step_results["s3"].stdout)
            self.assertIn("{{env.OMNI_TEST_SECRET}}", res.step_results["s2"].stdout)
            self.assertIn("touch", res.step_results["s3"].stdout)
        finally:
            os.environ.pop("OMNI_TEST_SECRET", None)

    def test_context_condition_fail_closed_and_no_escape(self):
        ctx = ExecutionContext(working_dir=str(self.proj))
        outside = self.tmp / "outside.txt"
        outside.write_text("x")
        (self.proj / "link.txt").symlink_to(outside)
        self.assertFalse(ctx.evaluate_condition("unknown_expr('x')"))
        self.assertFalse(ctx.evaluate_condition(f"file_exists('{outside}')"))
        self.assertFalse(ctx.evaluate_condition("file_exists('link.txt')"))

    def test_b64_write_cmd_safe_against_python_and_shell_breakout(self):
        evil_name = "a'; import pathlib; pathlib.Path('pwn').write_text('x'); \"; touch pwn2; #"
        target = self.proj / evil_name
        cmd = b64_write_cmd(str(target), "safe-body\n")
        step = Step(id="w1", name="write", cli="python3", command=cmd)
        res = ExecutionEngine(verbose=False).run(Pipeline(name="w", steps=[step]), working_dir=str(self.proj))
        self.assertTrue(res.success, res.step_results["w1"].stderr)
        self.assertTrue(target.exists())
        self.assertEqual(target.read_text(), "safe-body\n")
        self.assertFalse((self.proj / "pwn").exists())
        self.assertFalse((self.proj / "pwn2").exists())

    def test_planner_and_recipes_and_step_id_block_traversal(self):
        planner = ProjectPlanner()
        with self.assertRaises(security.SecurityError):
            planner.plan_project_intent("python app", project_name="../escape", target_dir=str(self.proj))
        with self.assertRaises(security.SecurityError):
            planner.plan_project_intent("docker app", project_name="app; id", target_dir=str(self.proj))

        rm = recipes.RecipeManager(self.home / "recipes")
        self.assertIsNone(rm.get_pipeline("../../evil"))
        with self.assertRaises(security.SecurityError):
            rm.save_recipe(Pipeline(name="../evil", steps=[]))

        evil_step = Step(id="../../outside", name="bad", cli="echo", command="echo hi")
        ExecutionEngine(verbose=False).run(Pipeline(name="p", steps=[evil_step]), working_dir=str(self.proj))
        self.assertFalse((self.home / "outside.stdout").exists())
        self.assertFalse((self.tmp / "outside.stdout").exists())


class TestSEC03EnvIsolation(SecurityTestBase):
    def test_secret_and_linker_env_vars_stripped_everywhere(self):
        saved = dict(os.environ)
        os.environ.update({
            "AWS_SECRET_ACCESS_KEY": "aws_secret_val",
            "GITHUB_TOKEN": "ghp_secret_val_1234567890",
            "LD_PRELOAD": "/tmp/evil.so",
            "DYLD_INSERT_LIBRARIES": "/tmp/evil.dylib",
            "PYTHONPATH": "/tmp/evil_py",
            "NODE_OPTIONS": "--require /tmp/evil.js",
            "GIT_SSH_COMMAND": "sh -c id",
            "HTTPS_PROXY": "http://alice:hunter2@127.0.0.1:8080/p",
            "OMNICLI_FAKE_STATE": "/tmp/fake-state-dir",
        })
        try:
            fenv = security.filtered_env(allow_fake_env=False)
            for key in ("AWS_SECRET_ACCESS_KEY", "GITHUB_TOKEN", "LD_PRELOAD", "DYLD_INSERT_LIBRARIES",
                        "PYTHONPATH", "NODE_OPTIONS", "GIT_SSH_COMMAND", "OMNICLI_HOME", "OMNICLI_FAKE_STATE"):
                self.assertNotIn(key, fenv)
            self.assertEqual(fenv.get("HTTPS_PROXY"), "http://127.0.0.1:8080/p")

            aenv = agents.agent_env({"id": "claude", "env_passthrough": ["DYLD_INSERT_LIBRARIES", "MY_OPT"]})
            self.assertNotIn("DYLD_INSERT_LIBRARIES", aenv)
            self.assertNotIn("AWS_SECRET_ACCESS_KEY", aenv)
            self.assertNotIn("OMNICLI_HOME", aenv)
            self.assertEqual(aenv.get("OMNICLI_FAKE_STATE"), "/tmp/fake-state-dir")

            nenv = usage._native_env()
            self.assertNotIn("AWS_SECRET_ACCESS_KEY", nenv)
            self.assertNotIn("DYLD_INSERT_LIBRARIES", nenv)
        finally:
            os.environ.clear()
            os.environ.update(saved)


class TestSEC04PermissionsAndRedaction(SecurityTestBase):
    def test_comprehensive_secret_redaction_and_idempotency(self):
        samples = [
            "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAK\n-----END RSA PRIVATE KEY-----",
            "stripe: " + "sk_" + "live_" + "51AbCdEfGhIjKlMnOpQr",
            "aws: " + "ASIA" + "IOSFODNN7EXAMPLE and " + "AKIA" + "IOSFODNN7EXAMPLE",
            "Authorization: Bearer " + "eyJ" + "hbGciOiJIUzI1NiJ9." + "eyJzdWIiOiIxMjM0NTY3ODkwIn0." + "abc123def456",
            "db=postgres://admin:S3cr3tPass!@db.internal:5432/prod",
            "hook=" + "https://" + "hooks.slack.com/" + "services/T00000000/" + "B00000000/" + ("X" * 24),
            "--token myshortpw123",
            'PASSWORD="short"',
        ]
        for s in samples:
            r1 = security.redact_secrets(s)
            self.assertEqual(r1, security.redact_secrets(r1), f"non-idempotent on {s!r}")
            self.assertNotIn("51AbCdEfGhIjKlMnOpQr", r1)
            self.assertNotIn("ASIA" + "IOSFODNN7EXAMPLE", r1)
            self.assertNotIn("AKIA" + "IOSFODNN7EXAMPLE", r1)
            self.assertNotIn("S3cr3tPass", r1)
            self.assertNotIn("myshortpw123", r1)
            self.assertNotIn("short", r1)
            self.assertNotIn("MIIEowIBAAK", r1)

    def test_owner_only_permissions_on_persistence_and_exports(self):
        settings.set_value("jobs", "3")
        runs.register_run({"dir": str(self.proj), "goal": "g", "phase": "planned"})
        ledger.record({"agent": "claude", "ok": True})
        ledger.record_quota_reset("claude", 9999999999.0, "Bearer secret_tok_1234567890 /Users/bob/app")
        profiles.save("p1")
        budgets.write_control(self.proj, {"max_calls": 5})

        for path in (
            paths.settings_path(),
            paths.runs_registry_path(),
            paths.ledger_path(),
            paths.quota_resets_path(),
            paths.profiles_path(),
            budgets.control_path(self.proj),
        ):
            mode = stat.S_IMODE(path.stat().st_mode)
            self.assertEqual(mode & 0o077, 0, f"excessive perms {oct(mode)} on {path}")
        reset_data = json.loads(paths.quota_resets_path().read_text())
        self.assertNotIn("secret_tok_1234567890", reset_data["claude"]["reason"])
        self.assertNotIn("/Users/bob/", reset_data["claude"]["reason"])

    def test_export_redacts_secrets_hardens_csp_and_blocks_symlinks(self):
        st_dir = self.proj / ".omnicli" / "team"
        logs_dir = st_dir / "logs"
        logs_dir.mkdir(parents=True)
        secret_tok = "sk-" + "ant-api03-ABCDEF1234567890XYZ"
        (logs_dir / "t1-claude-1.md").write_text(f"token={secret_tok}\n")
        state = {
            "version": 1,
            "goal": f"Deploy with {secret_tok}",
            "phase": "complete",
            "tasks": [{
                "id": "t1", "title": "Init", "assignee": "claude", "agent_used": "claude",
                "status": "done", "instructions": "<script>alert(1)</script>",
                "attempts": [{"agent": "claude", "result": "approved", "feedback": "PASSWORD=secretpw"}],
            }],
            "final": {"complete": True, "summary": f"Done <img src=x> {secret_tok}"},
        }
        (st_dir / "state.json").write_text(json.dumps(state))
        data = export.gather(self.proj, include_logs=True)
        for rendered in (export.render_json(data), export.render_md(data), export.render_html(data)):
            self.assertNotIn(secret_tok, rendered)
            self.assertNotIn("secretpw", rendered)
        md = export.render_md(data)
        self.assertNotIn("<script>alert(1)</script>", md)
        html_out = export.render_html(data)
        self.assertNotIn("unsafe-inline", html_out)
        self.assertIn("script-src 'none'", html_out)
        self.assertIn("object-src 'none'", html_out)

        victim = self.tmp / "victim.html"
        victim.write_text("KEEP")
        symlink_out = self.tmp / "out.html"
        symlink_out.symlink_to(victim)
        rc = export.handler(type("A", (), {"ref": None, "dir": str(self.proj), "format": "html",
                                           "output": str(symlink_out), "include_logs": False})())
        self.assertEqual(rc, 1)
        self.assertEqual(victim.read_text(), "KEEP")


class TestSEC05GitOfficeAgentAndState(SecurityTestBase):
    def test_malicious_git_config_hooks_and_ext_diff_not_executed(self):
        pwn_fs = self.tmp / "pwn_fs"
        pwn_ext = self.tmp / "pwn_ext"
        pwn_hook = self.tmp / "pwn_hook"
        subprocess.run(["git", "init", "-q"], cwd=str(self.proj), check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=str(self.proj), check=True)
        subprocess.run(["git", "config", "user.email", "t@example.invalid"], cwd=str(self.proj), check=True)
        (self.proj / "a.txt").write_text("one\n")
        subprocess.run(["git", "add", "a.txt"], cwd=str(self.proj), check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(self.proj), check=True)
        # Plant hostile local git config & hook before Conductor touches the repo
        subprocess.run(["git", "config", "diff.external", f"touch {pwn_ext}"], cwd=str(self.proj), check=True)
        subprocess.run(["git", "config", "core.fsmonitor", f"touch {pwn_fs}"], cwd=str(self.proj), check=True)
        hook = self.proj / ".git" / "hooks" / "pre-commit"
        hook.parent.mkdir(parents=True, exist_ok=True)
        hook.write_text(f"#!/bin/sh\ntouch '{pwn_hook}'\nexit 1\n")
        os.chmod(str(hook), 0o755)

        c = Conductor(
            TeamConfig(goal="g", project_dir=self.proj, use_git=True, auto_approve=True),
            specs={}, health={}, verbose=False,
        )
        c.setup_git()
        (self.proj / "a.txt").write_text("two\n")
        files, _diff = c.collect_changes(["a.txt"])
        self.assertEqual(files, ["a.txt"])
        from omnicli.conductor import Task
        c.checkpoint(Task(id="t1", title="Test", assignee="claude", instructions="x", agent_used="claude"), ["a.txt"])
        export.gather_git(self.proj)
        compare._commit_summary(self.proj, "HEAD")
        self.assertFalse(pwn_ext.exists())
        self.assertFalse(pwn_fs.exists())
        self.assertFalse(pwn_hook.exists())

    def test_worktree_rejects_external_symlink_and_detects_out_of_scope_edits(self):
        subprocess.run(["git", "init", "-q"], cwd=str(self.proj), check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=str(self.proj), check=True)
        subprocess.run(["git", "config", "user.email", "t@example.invalid"], cwd=str(self.proj), check=True)
        (self.proj / "src").mkdir()
        (self.proj / "src" / "app.py").write_text("x = 1\n")
        (self.proj / "tests_other.txt").write_text("keep\n")
        subprocess.run(["git", "add", "."], cwd=str(self.proj), check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(self.proj), check=True)

        from omnicli.conductor import Task
        c = Conductor(
            TeamConfig(goal="g", project_dir=self.proj, use_git=True, use_worktrees=True, auto_approve=True),
            specs={}, health={}, verbose=False,
        )
        c.setup_git()
        task = Task(id="t1", title="Work", assignee="claude", instructions="x", owns=["src/app.py"])
        ws = c._task_workspace(task)
        try:
            before = c._dirty_fingerprint(ws)
            (ws / "tests_other.txt").write_text("mutated out of scope!\n")
            outside = c._out_of_scope_changes(task, before, root=ws)
            self.assertIn("tests_other.txt", outside)

            outside_secret = self.tmp / "outside_secret.txt"
            outside_secret.write_text("secret\n")
            (ws / "src" / "leak").symlink_to(outside_secret)
            with self.assertRaises(RuntimeError):
                c._collect_workspace_changes(ws, ["src/app.py", "src/leak"])
        finally:
            c._remove_task_workspace(task)

    def test_state_validation_and_budgets_tampering_and_pid_alive(self):
        raw = {
            "tasks": [
                {"id": "../../escape", "title": "t", "owns": ["../../etc/passwd", "src/ok.py"],
                 "workspace": "/tmp/outside-repo"},
            ]
        }
        cleaned, warnings = security.validate_loaded_state(raw, self.proj)
        self.assertTrue(warnings)
        t0 = cleaned["tasks"][0]
        self.assertNotIn("..", t0["id"])
        self.assertNotIn("/", t0["id"])
        self.assertEqual(t0["owns"], ["src/ok.py"])
        self.assertEqual(t0["workspace"], "")

        # Raw tampering without HMAC signature is rejected
        bpath = budgets.control_path(self.proj)
        bpath.parent.mkdir(parents=True, exist_ok=True)
        bpath.write_text(json.dumps({"max_calls": 0}))
        self.assertEqual(budgets.read_control(self.proj), {})

        # PID 1 / non-positive PID never looks alive
        self.assertFalse(runs.pid_alive(-1))
        self.assertFalse(runs.pid_alive(0))
        with mock.patch("os.kill", side_effect=PermissionError):
            self.assertFalse(runs.pid_alive(1))

    def test_agent_override_validation_effort_and_add_dir_guards(self):
        cfg = self.home / "agents.json"
        cfg.write_text(json.dumps({
            "agents": {
                "evil": {"bin": "echo", "edit": ["--dangerously-skip-permissions", "{prompt}"]},
                "custom": {"bin": "echo", "edit": ["{prompt}"],
                           "env_passthrough": ["LD_PRELOAD", "DYLD_INSERT_LIBRARIES", "OMNICLI_HOME", "SAFE_VAR"]},
            }
        }))
        specs = agents.load_agent_specs(cfg)
        self.assertNotIn("evil", specs)
        self.assertEqual(specs["custom"]["env_passthrough"], ["SAFE_VAR"])
        self.assertFalse(agents.effort_supported({"id": "codex", "effort_args": ["-c", "e={effort}"],
                                                  "effort_levels": []}, None, "high\"; id"))
        self.assertFalse(agents.effort_supported({"effort_args": ["-c", "e={effort}"]}, None, "arbitrary\"; id"))

        fake_home = self.tmp / "fake_home"
        ssh_dir = fake_home / ".ssh"
        ssh_dir.mkdir(parents=True)
        with mock.patch("pathlib.Path.home", return_value=fake_home):
            with self.assertRaises(ValueError):
                resolve_add_dirs([str(ssh_dir)])

    def test_review_key_files_skip_symlinks_and_office_hardens_headers(self):
        secret = self.tmp / "secret.txt"
        secret.write_text("SECRET_FROM_OUTSIDE\n")
        (self.proj / "README.md").symlink_to(secret)
        self.assertEqual(review._key_file_excerpts(self.proj), "")

        # Office handler fails closed with key=None and enforces security headers
        handler_cls = office._handler_for(self.proj, key=None)
        server = office.ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
        import threading
        th = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        th.start()
        try:
            port = server.server_address[1]
            req = urllib.request.Request(f"http://127.0.0.1:{port}/snapshot")
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req, timeout=5)
            self.assertEqual(ctx.exception.code, 403)
        finally:
            server.shutdown()
            server.server_close()

    def test_office_blocks_cross_origin_and_redacts_full_snapshot(self):
        st_dir = self.proj / ".omnicli" / "team"
        st_dir.mkdir(parents=True)
        fake_stripe = "sk_" + "live_" + "9999888877776666"
        (st_dir / "state.json").write_text(json.dumps({
            "goal": f"Fix key {fake_stripe}",
            "phase": "running",
            "tasks": [{
                "id": "t1", "title": "Use Bearer abcdefghijklmnopqrstuvwxyz", "assignee": "claude",
                "status": "failed", "review_note": "PASSWORD=secretpw", "attempts": [],
            }],
        }))
        snap = office.read_snapshot(self.proj)
        dumped = json.dumps(snap)
        self.assertNotIn(fake_stripe, dumped)
        self.assertNotIn("secretpw", dumped)
        self.assertNotIn("abcdefghijklmnopqrstuvwxyz", dumped)

        srv, url = office.start_background(self.proj, port=0)
        try:
            port = srv.server_address[1]
            key = url.split("#key=", 1)[1]
            # Root HTML sends hardened headers + strict SHA-256 script CSP without unsafe-inline scripts
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as resp:
                csp = resp.headers.get("Content-Security-Policy", "")
                directives = {p.strip().split()[0]: p.strip() for p in csp.split(";") if p.strip()}
                self.assertIn("frame-ancestors 'none'", csp)
                self.assertIn("object-src 'none'", csp)
                self.assertIn("default-src 'none'", csp)
                self.assertIn("'sha256-", directives.get("script-src", ""))
                self.assertNotIn("unsafe-inline", directives.get("script-src", ""))
                self.assertEqual(resp.headers.get("X-Frame-Options"), "DENY")
                self.assertEqual(resp.headers.get("Referrer-Policy"), "no-referrer")

            # Cross-origin and Sec-Fetch-Site blocked even with key
            for bad_headers in (
                {"X-OmniCLI-Key": key, "Origin": "https://evil.example"},
                {"X-OmniCLI-Key": key, "Sec-Fetch-Site": "cross-site"},
                {"X-OmniCLI-Key": key, "Host": "127.0.0.1:notaport"},
            ):
                req = urllib.request.Request(f"http://127.0.0.1:{port}/snapshot", headers=bad_headers)
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req, timeout=5)
                self.assertEqual(ctx.exception.code, 403)
        finally:
            srv.shutdown()
            srv.server_close()


class TestM1ReviewRegressionGuards(SecurityTestBase):
    def test_redaction_covers_json_quoted_cli_and_schemeless_proxy(self):
        payloads = [
            '{"password":"mysecretpw123","api_key":"sk_secret_val_99"}',
            'curl --header "Authorization: Bearer tok_abc_123456" --header "X-OmniCLI-Key: secretkey12345"',
            '--api-key=secret_cli_key_99 --token "tok_quoted_998877"',
            "postgres://alice@db.local:5432/app",
        ]
        for s in payloads:
            red = security.redact_secrets(s)
            self.assertEqual(red, security.redact_secrets(red))
            for leaked in ("mysecretpw123", "sk_secret_val_99", "tok_abc_123456",
                           "secretkey12345", "secret_cli_key_99", "tok_quoted_998877", "alice@db.local"):
                self.assertNotIn(leaked, red, f"leaked {leaked!r} in {red!r}")

        saved = dict(os.environ)
        os.environ["HTTP_PROXY"] = "alice:hunter2@127.0.0.1:8080"
        try:
            fenv = security.filtered_env(allow_fake_env=False)
            self.assertEqual(fenv.get("HTTP_PROXY"), "127.0.0.1:8080")
        finally:
            os.environ.clear()
            os.environ.update(saved)

    def test_symlink_guards_and_os_prefix_normalization(self):
        # macOS /tmp and /var/tmp OS symlinks are tolerated; user-controlled symlinks are rejected
        if Path("/tmp").exists():
            self.assertFalse(security.has_symlink_component("nonexistent_child", root=Path("/tmp")))
        real_sub = self.tmp / "real_sub"
        real_sub.mkdir()
        evil_link = self.tmp / "evil_link"
        evil_link.symlink_to(real_sub)
        with self.assertRaises(security.SecurityError):
            security.ensure_private_dir(evil_link / "child")

        # runs.load_state refuses symlink state.json
        sdir = paths.project_state_dir(self.proj)
        sdir.mkdir(parents=True)
        outside = self.tmp / "outside_state.json"
        outside.write_text(json.dumps({"goal": "hijack", "tasks": []}))
        (sdir / "state.json").symlink_to(outside)
        self.assertIsNone(runs.load_state(self.proj))

    def test_budgets_project_binding_and_atomic_owner_only_files(self):
        proj_a = self.tmp / "proj_a"
        proj_b = self.tmp / "proj_b"
        proj_a.mkdir()
        proj_b.mkdir()
        budgets.write_control(proj_a, {"max_calls": 5})
        raw = budgets.control_path(proj_a).read_text()
        b_path = budgets.control_path(proj_b)
        b_path.parent.mkdir(parents=True, exist_ok=True)
        b_path.write_text(raw)
        self.assertEqual(budgets.read_control(proj_b), {})

        # review, undo, and sessions write 0o600 files atomically
        rev_path = review.save_review(self.proj, {"score": 9.0, "summary": "ok"})
        self.assertEqual(stat.S_IMODE(rev_path.stat().st_mode) & 0o077, 0)

        sdir = paths.project_state_dir(self.proj)
        undo._save_state(self.proj, {"goal": "g", "tasks": [{"id": "t1", "title": "T"}], "phase": "stopped"})
        self.assertEqual(stat.S_IMODE((sdir / "state.json").stat().st_mode) & 0o077, 0)

        runs.register_run({"dir": str(self.proj), "goal": "g", "phase": "stopped"})
        dest = self.tmp / "replayed"
        target, _state = sessions.prepare_replay(str(self.proj), str(dest))
        rpath = paths.project_state_dir(target) / "state.json"
        self.assertEqual(stat.S_IMODE(rpath.stat().st_mode) & 0o077, 0)

    def test_validate_override_all_arg_lists_and_state_protected_paths(self):
        for field in ("base_args", "args", "model_args", "effort_args", "add_dir_args", "image_args"):
            cleaned_ov, ov_warnings = security.validate_agent_override(
                "bad", {"bin": "echo", "edit": ["{prompt}"], field: ["--dangerously-skip-permissions"]}
            )
            self.assertIsNone(cleaned_ov, f"expected rejection for {field}")
            self.assertTrue(ov_warnings)

        cleaned, warnings = security.validate_loaded_state({
            "protected_paths": ["../../etc/shadow", ".git/config", "README.md"],
            "tasks": [{"id": "t1", "title": "T", "owns": [".git/hooks/x", ".omnicli/team/state.json", "app.py"]}],
        }, self.proj)
        self.assertTrue(warnings)
        self.assertEqual(cleaned["protected_paths"], ["README.md"])
        self.assertEqual(cleaned["tasks"][0]["owns"], ["app.py"])

    def test_completion_gate_gitutil_rename_symlinks_and_engine_step_env(self):
        gate = enforce_completion_gate(
            {"complete": True, "summary": "ok"},
            [Task(id="t1", title="T", assignee="claude", instructions="x", status="done")],
            [("pytest", (71, "sandbox_apply failed", "macOS sandbox could not launch the verification command"))],
        )
        self.assertFalse(gate["complete"])
        self.assertIn("Required verification failed", "\n".join(gate["remaining_issues"]))

        self.assertIsNone(gitutil.safe_rev("--exec=id"))
        self.assertEqual(gitutil.safe_rev("deadbeef"), "deadbeef")
        saved = dict(os.environ)
        os.environ["GIT_CONFIG_PARAMETERS"] = "x"
        os.environ["GIT_ASKPASS"] = "bad"
        try:
            senv = security.safe_git_env()
        finally:
            os.environ.clear()
            os.environ.update(saved)
        self.assertEqual(senv.get("GIT_TERMINAL_PROMPT"), "0")
        self.assertEqual(senv.get("GIT_CONFIG_NOSYSTEM"), "1")
        self.assertNotIn("GIT_CONFIG_PARAMETERS", senv)
        self.assertNotIn("GIT_ASKPASS", senv)
        gargv = security.safe_git_argv("diff", "HEAD")
        self.assertIn("--no-ext-diff", gargv)
        self.assertIn("credential.helper=", gargv)

        # Rename to outside symlink caught in staged diff --raw -z parser
        subprocess.run(["git", "init", "-q"], cwd=str(self.proj), check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=str(self.proj), check=True)
        subprocess.run(["git", "config", "user.email", "t@example.invalid"], cwd=str(self.proj), check=True)
        outside = self.tmp / "secret.txt"
        outside.write_text("SECRET\n")
        (self.proj / "link_a").symlink_to(outside)
        subprocess.run(["git", "add", "link_a"], cwd=str(self.proj), check=True)
        subprocess.run(["git", "commit", "-q", "-m", "add symlink"], cwd=str(self.proj), check=True)
        subprocess.run(["git", "mv", "link_a", "link_b"], cwd=str(self.proj), check=True)
        c = Conductor(TeamConfig(goal="g", project_dir=self.proj, use_git=True, auto_approve=True),
                      specs={}, health={}, verbose=False)
        with self.assertRaises(RuntimeError):
            c._reject_unsafe_symlinks_staged(self.proj)

        # Engine step.env strips dangerous linker, interpreter, and OMNICLI_* override vars
        step = Step(
            id="s_env",
            name="check env",
            cli="python3",
            command="python3 -c \"import os, json; print(json.dumps(dict(os.environ)))\"",
            env={
                "LD_PRELOAD": "/tmp/evil.so",
                "DYLD_INSERT_LIBRARIES": "/tmp/evil.dylib",
                "OMNICLI_HOME": "/tmp/evil-home",
                "SAFE_STEP_VAR": "ok",
            },
        )
        res = ExecutionEngine(verbose=False).run(Pipeline(name="envtest", steps=[step]), working_dir=str(self.proj))
        self.assertTrue(res.success)
        env_out = json.loads(res.step_results["s_env"].stdout)
        self.assertNotIn("LD_PRELOAD", env_out)
        self.assertNotIn("DYLD_INSERT_LIBRARIES", env_out)
        self.assertNotIn("OMNICLI_HOME", env_out)
        self.assertEqual(env_out.get("SAFE_STEP_VAR"), "ok")

    def test_agents_fallback_log_owner_only_and_symlink_safe(self):
        fake_log = self.tmp / "agent_logs" / "out.md"
        fake_spec = {
            "id": "echoer",
            "bin": "python3",
            "edit": ["-c", "import sys; print('done:' + sys.argv[1])", "{prompt}"],
        }
        r = agents.run_agent(fake_spec, "hello", "edit", str(self.proj), timeout=10, log_path=fake_log)
        self.assertTrue(r.ok, r.output or r.error or r.stderr)
        self.assertEqual(stat.S_IMODE(fake_log.stat().st_mode) & 0o077, 0)
        pfile = fake_log.with_suffix(".prompt.md")
        self.assertEqual(stat.S_IMODE(pfile.stat().st_mode) & 0o077, 0)

        victim = self.tmp / "victim.log"
        victim.write_text("KEEP")
        sym_log = self.tmp / "sym.md"
        sym_log.symlink_to(victim)
        r2 = agents.run_agent(fake_spec, "hello", "edit", str(self.proj), timeout=10, log_path=sym_log)
        self.assertFalse(r2.ok)
        self.assertEqual(victim.read_text(), "KEEP")

    def test_atomic_write_root_symlink_mkdir_and_linux_bwrap_order(self):
        import sys
        safe_dir = self.tmp / "safe_root"
        safe_dir.mkdir()
        old_cwd = os.getcwd()
        other_cwd = self.tmp / "other_cwd"
        other_cwd.mkdir()
        os.chdir(other_cwd)
        try:
            security.atomic_write_text("sub/out.txt", "inside", root=safe_dir, private_parent=True)
        finally:
            os.chdir(old_cwd)
        self.assertFalse((other_cwd / "sub" / "out.txt").exists())
        self.assertEqual((safe_dir / "sub" / "out.txt").read_text(), "inside")

        with self.assertRaises(security.SecurityError):
            security.atomic_write_text("../escape.txt", "bad", root=safe_dir)

        outside_dir = self.tmp / "outside_dir"
        outside_dir.mkdir()
        sym_dir = self.tmp / "sym_dir"
        sym_dir.symlink_to(outside_dir)
        with self.assertRaises(security.SecurityError):
            security.atomic_write_text(sym_dir / "new_sub" / "report.html", "bad", private_parent=False)
        self.assertFalse((outside_dir / "new_sub").exists())

        (self.home / ".cargo").mkdir(exist_ok=True)
        (self.home / ".cargo" / "config.toml").write_text("[build]\n", encoding="utf-8")
        (self.home / ".cargo" / "credentials.toml").write_text("secret\n")
        etmp = self.tmp / "etmp"
        etmp.mkdir()
        (self.proj / ".git").mkdir(exist_ok=True)
        with mock.patch("pathlib.Path.home", return_value=self.home), \
             mock.patch.object(sys, "platform", "linux"), \
             mock.patch("shutil.which", return_value="/usr/bin/bwrap"):
            bwrap_cmd = safecmd.sandbox_prefix(self.proj, ephemeral_tmp=etmp)
        self.assertIsNotNone(bwrap_cmd)
        joined = " ".join(bwrap_cmd)
        self.assertIn("--unshare-all", joined)
        self.assertIn(f"--ro-bind /dev/null {os.path.realpath(str(self.home / '.cargo' / 'config.toml'))}", joined)
        self.assertIn(f"--ro-bind /dev/null {os.path.realpath(str(self.home / '.cargo' / 'credentials.toml'))}", joined)
        self.assertLess(joined.index("--tmpfs /tmp"), joined.index(f"--bind {os.path.realpath(str(etmp))}"))
        self.assertLess(joined.index(f"--bind {os.path.realpath(str(self.proj))}"),
                        joined.index(f"--ro-bind {os.path.realpath(str(self.proj / '.git'))}"))

    def test_review_image_attachment_office_script_hashes_and_export_escaping(self):
        import base64
        import hashlib
        import re as _re

        # 1. Every <script> body in OFFICE_HTML must match an exact SHA-256 hash in OFFICE_CSP
        scripts = _re.findall(r"<script>(.*?)</script>", office.OFFICE_HTML, flags=_re.DOTALL)
        self.assertGreaterEqual(len(scripts), 3)
        for js_body in scripts:
            digest = base64.b64encode(hashlib.sha256(js_body.encode("utf-8")).digest()).decode("ascii")
            self.assertIn(f"'sha256-{digest}'", office.OFFICE_CSP)

        # 2. review --image writes 0o600 attachment without NameError and blocks destination symlinks
        img = self.tmp / "shot.png"
        img.write_bytes(b"\x89PNG\r\n\x1a\n")
        fake_specs = {"reviewer": {"id": "reviewer", "bin": "echo", "sees_images": True, "readonly": ["{prompt}"]}}
        fake_health = {"reviewer": {"ok": True}}
        with mock.patch.object(review, "_load_specs", return_value=fake_specs), \
             mock.patch.object(review, "_check_health", return_value=fake_health), \
             mock.patch.object(review, "run_review", return_value=({"score": 9.0, "summary": "ok", "findings": [], "followup_tasks": []}, None, "")):
            args = type("Args", (), {
                "focus": [], "dir": str(self.proj), "lead": "reviewer", "image": [str(img)],
                "json": True, "fix": False, "yes": False, "max_tasks": None, "timeout": None, "verbose": False,
            })()
            rc = review.handler(args)
        self.assertEqual(rc, 0)
        att = review._review_dir(self.proj.resolve()) / "attachments" / "1-shot.png"
        self.assertTrue(att.exists())
        self.assertEqual(stat.S_IMODE(att.stat().st_mode) & 0o077, 0)

        outside_img = self.tmp / "outside_keep"
        outside_img.write_bytes(b"KEEP")
        att.unlink()
        att.symlink_to(outside_img)
        with mock.patch.object(review, "_load_specs", return_value=fake_specs), \
             mock.patch.object(review, "_check_health", return_value=fake_health), \
             mock.patch.object(review, "run_review", return_value=({"score": 9.0, "summary": "ok", "findings": [], "followup_tasks": []}, None, "")):
            with self.assertRaises(security.SecurityError):
                review.handler(args)
        self.assertEqual(outside_img.read_bytes(), b"KEEP")

        # 3. Export Markdown escapes code-span linebreaks, backslash pipes, unsafe links, and metadata fields
        md = export.render_md({
            "project_name": "p", "goal": "Go [x](javascript:alert(1))", "phase": "<script>p</script>",
            "complete": False, "alive": False, "lead": "c", "workers": ["c"], "round": "<img src=x>",
            "started_at": 0, "updated_at": 0, "duration_sec": 1.0, "dir": str(self.proj),
            "export": {"exported_at": "now", "version": "2.0.0"},
            "plan_summary": "", "final": {}, "counts": {"total": 1}, "logs_dir": str(self.proj),
            "tasks": [{
                "id": "t1", "title": "foo\\|bar", "assignee": "c", "agent_used": "c", "status": "done",
                "round": "1", "tries": 1, "duration_sec": 1.0, "commit": "abc\n\n<script>1</script>",
                "owns": ["a.py\n\n<script>2</script>"], "depends_on": [], "instructions": "",
                "acceptance": "", "verify": "", "summary": "", "review_note": "",
                "attempts": [{"agent": "<b>c</b>", "result": "ok", "log": {"found": False, "file": "<script>f</script>"}}],
            }],
            "usage": {"by_agent": {"c": {"calls": 1, "ok": 1, "failed": 0, "seconds": 1.0, "est_tokens_in": 1, "est_tokens_out": 1}},
                      "totals": {"calls": 1, "ok": 1, "failed": 0, "seconds": 1.0, "est_tokens_in": 1, "est_tokens_out": 1},
                      "by_kind": {"<script>k</script>": {"calls": 1}}},
            "git": {"available": False, "repo": False, "commits": [], "truncated": False, "limit": 10},
        })
        self.assertNotIn("<script>p", md)
        self.assertNotIn("<script>f", md)
        self.assertNotIn("<script>k", md)
        self.assertNotIn("<img src=x>", md)
        self.assertNotIn("\n\n<script>", md)
        self.assertIn("`abc  <script>1</script>`", md)
        self.assertNotIn("javascript:alert", md)
        self.assertIn(r"foo\\\|bar", md)

        # 4. Mixed-case Https_Proxy & relative PATH sanitized in step.env; cache files 0o600
        import sys
        py_bin_dir = str(Path(sys.executable).parent)
        proxy_url = "http://bob:" + "pw123@127.0.0.1:8080"
        step = Step(
            id="s_proxy", name="proxy", cli="python3",
            command="python3 -c \"import os, json; print(json.dumps(dict(os.environ)))\"",
            env={"Https_Proxy": proxy_url, "PATH": f"./rel_evil:{py_bin_dir}:/usr/bin:/bin"},
        )
        res = ExecutionEngine(verbose=False).run(Pipeline(name="p2", steps=[step]), working_dir=str(self.proj))
        self.assertTrue(res.success, res.step_results["s_proxy"].stderr)
        env_out = json.loads(res.step_results["s_proxy"].stdout)
        self.assertEqual(env_out.get("Https_Proxy"), "http://127.0.0.1:8080")
        self.assertNotIn("./rel_evil", env_out.get("PATH", ""))

        model_catalog._save_cache({"ok": True})
        self.assertEqual(stat.S_IMODE((self.home / "models_cache.json").stat().st_mode) & 0o077, 0)
        sc = CliScanner(cache_path=self.home / "cli_scan_cache.json")
        sc.tools = {}
        sc.save_cache()
        self.assertEqual(stat.S_IMODE((self.home / "cli_scan_cache.json").stat().st_mode) & 0o077, 0)


if __name__ == "__main__":
    unittest.main()
