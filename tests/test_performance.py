"""Regression tests for M5 performance optimizations and reproducible benchmarks."""

from __future__ import annotations

import contextlib
import io
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

os.environ.setdefault("OMNICLI_HOME", tempfile.mkdtemp(prefix="omnicli-perf-init-"))

from omnicli import cli, ledger, paths, security
from omnicli.commands import _logs_parse
from scripts.benchmark import run_benchmarks


class PerformanceInvariantsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="omnicli-m5-perf-"))
        self.prev_home = os.environ.get("OMNICLI_HOME")
        os.environ["OMNICLI_HOME"] = str(self.tmp / "home")

    def tearDown(self):
        if self.prev_home is None:
            os.environ.pop("OMNICLI_HOME", None)
        else:
            os.environ["OMNICLI_HOME"] = self.prev_home
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_cli_lazy_imports_and_compat_getattr(self):
        repo_root = Path(__file__).resolve().parent.parent
        code = (
            "import sys; import omnicli.cli as c; "
            "heavy = [m for m in ('omnicli.engine', 'omnicli.scanner', 'omnicli.planner', 'omnicli.recipes') "
            "if m in sys.modules]; "
            "assert not heavy, f'eager heavy imports: {heavy}'; "
            "assert all(getattr(c, k) is not None for k in "
            "('ExecutionEngine', 'Pipeline', 'Step', 'ProjectPlanner', 'RecipeManager', 'CliScanner'))"
        )
        res = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(repo_root),
            env=dict(os.environ, PYTHONPATH=str(repo_root)),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res.returncode, 0, res.stderr or res.stdout)
        with self.assertRaises(AttributeError):
            _ = cli.nonexistent_attr_xyz  # type: ignore[attr-defined]

    def test_cli_fast_paths_help_passthrough_and_no_eager_scanner(self):
        out_v = io.StringIO()
        with contextlib.redirect_stdout(out_v):
            rc_v = cli.main(["--no-banner", "--version"])
        self.assertEqual(rc_v, 0)
        self.assertIn("omnicli v", out_v.getvalue())

        # Help preserves full subcommand discovery without skipping register_all.
        out_h = io.StringIO()
        with contextlib.redirect_stdout(out_h), self.assertRaises(SystemExit) as cm:
            cli.main(["-h"])
        self.assertEqual(cm.exception.code, 0)
        self.assertIn("skills", out_h.getvalue())
        self.assertIn("eval", out_h.getvalue())

        # Pluggable command `skills` never instantiates CliScanner.
        with mock.patch("omnicli.scanner.CliScanner", side_effect=AssertionError("CliScanner not needed")):
            out_s = io.StringIO()
            with contextlib.redirect_stdout(out_s):
                rc_s = cli.main(["--no-banner", "skills", "--json"])
            self.assertEqual(rc_s, 0)

        # Non-global passthrough command (`echo --version`) still executes passthrough instead of OmniCLI --version.
        out_p = io.StringIO()
        with mock.patch("omnicli.cli.handle_chain"), \
             mock.patch("omnicli.engine.ExecutionEngine.run") as run_mock:
            run_mock.return_value = mock.Mock(success=True, step_results={})
            with contextlib.redirect_stdout(out_p):
                rc_p = cli.main(["echo", "--version"])
            self.assertEqual(rc_p, 0)
            self.assertTrue(run_mock.called)

    def test_fast_path_redaction_preserves_all_secret_patterns(self):
        high_ent = "Zx9KpQ2mN7vR4tW8yB5cF1hJ3dL6sG0a" + "Pq"
        webhook = "https://discord.com/api/" + "webhooks/123456/secretTokenAbc123"
        win_path = "C:\\Users\\alice\\AppData\\Local\\secret.txt"
        samples = [
            ("Authorization: Bearer topsecrettokenvalue1234", "topsecrettokenvalue1234", "<redacted>"),
            ("Proxy-Authorization: Basic dXNlcjpzZWNyZXRwYXNz", "dXNlcjpzZWNyZXRwYXNz", "<redacted>"),
            ("X-OmniCLI-Key: secretkey987654", "secretkey987654", "<redacted>"),
            ("MY_API_KEY\n:\n\"supersecret12345\"", "supersecret12345", "<redacted>"),
            ("database_url=postgres://admin:pw123@db.local/app", "pw123", "<redacted>"),
            ("cookie: sessionvalue1234567890", "sessionvalue1234567890", "<redacted>"),
            ("cmd --api-key=secret_token_987 --password superpw", "secret_token_987", "<redacted>"),
            ("cmd --password=anothersecretpw", "anothersecretpw", "<redacted>"),
            (webhook, "secretTokenAbc123", "<redacted>"),
            ("https://alice:hunter2@example.com/repo.git", "hunter2", "<redacted>@"),
            ("-----BEGIN RSA PRIVATE KEY-----\nabc\n-----END RSA PRIVATE KEY-----", "PRIVATE KEY", "<redacted>"),
            ("visit ~/secrets/id_rsa and /Users/alice/.ssh/config", "alice/.ssh", "<path>"),
            (win_path, "alice", "<path>"),
            ("contact sec@example.com", "sec@example.com", "<email>"),
            ("token " + high_ent, high_ent, "<redacted>"),
        ]
        for raw, secret_part, marker in samples:
            out = security.redact_secrets(
                raw, redact_paths=True, redact_emails=True, redact_high_entropy=True,
            )
            self.assertIn(marker, out, f"missing marker for: {raw!r}")
            self.assertNotIn(secret_part, out, f"unredacted leak in: {out!r}")

    def test_single_pass_agent_reliability_and_malformed_ledger_guards(self):
        entries = [
            {"ts": 100.0, "agent": "a1", "kind": "task", "ok": True, "timed_out": False},
            {"ts": 110.0, "agent": "a1", "kind": "task", "ok": False, "timed_out": True},
            {"ts": 120.0, "agent": "a2", "kind": "task", "ok": True, "timed_out": False},
            {"ts": 125.0, "agent": "a1", "kind": "eval_fake", "ok": False, "timed_out": True},
        ]
        batch = ledger._all_agent_reliabilities(entries, 200.0, agent_filter=["a1", "a2"])
        self.assertEqual(batch["a1"], ledger.agent_reliability("a1", entries=entries, now=200.0))
        self.assertEqual(batch["a2"], ledger.agent_reliability("a2", entries=entries, now=200.0))

        # Corrupt disk JSONL with non-JSON lines, JSON array lines (not objects), and unhashable list/dict agent values
        paths.ledger_path().parent.mkdir(parents=True, exist_ok=True)
        paths.ledger_path().write_text(
            '[1, 2, 3]\n"just a string"\n'
            '{"ts": 100.0, "agent": ["bad"], "ok": true}\n'
            '{"ts": 100.0, "agent": {"nested": 1}, "ok": true}\n'
            '{"ts": 100.0, "agent": "a1", "ok": true}\n',
            encoding="utf-8",
        )
        paths.skill_outcomes_path().write_text(
            '[1, 2]\n"bad"\n'
            '{"ts": 100.0, "agent": ["bad"], "category": "backend", "task_id": "t0", "status": "done", "approved_first_try": true}\n'
            '{"ts": 100.0, "agent": "a1", "category": "backend", "task_id": "t1", "status": "done", "approved_first_try": true}\n',
            encoding="utf-8",
        )
        self.assertEqual(len(ledger.read()), 3)
        self.assertEqual(len(ledger.task_outcomes()), 2)
        rk = ledger.skill_rankings(now=200.0)
        self.assertEqual(len(rk), 1)
        self.assertEqual(rk[0]["agent"], "a1")
        sc = ledger.score_candidates(["a1", "a2"], category="backend", now=200.0)
        self.assertEqual(sc[0]["agent"], "a1")
        self.assertEqual(ledger.agent_reliability("a1", now=200.0)["calls"], 1)

    def test_collect_entries_scandir_skips_symlinks(self):
        logs_dir = self.tmp / "team_logs"
        logs_dir.mkdir()
        (logs_dir / "t1-a1-1.md").write_text("ok\n", encoding="utf-8")
        outside = self.tmp / "outside.md"
        outside.write_text("secret\n", encoding="utf-8")
        (logs_dir / "t2-a1-1.md").symlink_to(outside)

        entries = _logs_parse.collect_entries(logs_dir, state=None, known_agents=("a1",))
        self.assertEqual([e["task"] for e in entries], ["t1"])

        link_dir = self.tmp / "link_logs"
        link_dir.symlink_to(logs_dir)
        self.assertEqual(_logs_parse.collect_entries(link_dir, state=None, known_agents=("a1",)), [])

    def test_benchmark_runner_smoke_preserves_omnicli_home(self):
        expected_home = os.environ.get("OMNICLI_HOME")
        data = run_benchmarks(cli_runs=1)
        self.assertEqual(os.environ.get("OMNICLI_HOME"), expected_home)
        self.assertIn("cli_cold_start", data)
        self.assertGreater(data["cli_cold_start"]["median_ms"], 0.0)
        self.assertIn("redact_plain_1mb_ms", data["runtime"])


if __name__ == "__main__":
    unittest.main()
