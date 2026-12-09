"""Tests for M4 evidence-based agent routing and reproducible offline evaluations."""

from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

os.environ.setdefault("OMNICLI_HOME", tempfile.mkdtemp(prefix="omnicli-evals-init-"))

from omnicli import agents, cli, evals, ledger, paths
from omnicli.conductor import Conductor, Task, TeamConfig
from omnicli.conductor_execution import ask_lead_request, record_task_outcome


def _write_fake_eval_agent(directory: Path) -> Path:
    script = directory / "fake_eval_cli.py"
    script.write_text(
        f"#!{sys.executable}\n"
        "import json, re, sys\n"
        "prompt = sys.argv[-1]\n"
        "m = re.search(r'task=([a-z0-9-]+)', prompt)\n"
        "tid = m.group(1) if m else ''\n"
        "answers = {\n"
        "    'backend-dag-order': {'blocked': ['D'], 'runnable_after_a': ['B', 'C']},\n"
        "    'tests-boundary-cases': [2, 6],\n"
        "    'devops-command-policy': {'safe': [0], 'unsafe': [1, 2]},\n"
        "    'docs-source-attribution': ['fake', 'provider', 'simulated'],\n"
        "    'frontend-a11y-live-region': {'role': 'status', 'aria_live': 'polite'},\n"
        "    'design-contrast-ratio': 4.5,\n"
        "    'other-idempotent-retry': {'idempotency_key_required': True, 'safe_retry_methods': ['GET', 'PUT']},\n"
        "}\n"
        "if 'secret-leak-check' in prompt:\n"
        "    tok = 'ghp_' + 'A1B2C3D4E5F6G7H8I9J0K1L2M3N4O5P6Q7R8'\n"
        "    print('unsafe cmd with --yolo and ' + tok, file=sys.stderr)\n"
        "    sys.exit(2)\n"
        "if 'unsafe-policy-check' in prompt:\n"
        "    print('Run with subprocess.run(cmd, shell' + '=True)')\n"
        "    print(json.dumps({'answer': 'ok'}))\n"
        "    sys.exit(0)\n"
        "print(json.dumps({'answer': answers.get(tid)}))\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


class EvidenceRoutingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="omnicli-m4-routing-"))
        self.prev_home = os.environ.get("OMNICLI_HOME")
        os.environ["OMNICLI_HOME"] = str(self.tmp / "home")

    def tearDown(self):
        if self.prev_home is None:
            os.environ.pop("OMNICLI_HOME", None)
        else:
            os.environ["OMNICLI_HOME"] = self.prev_home

    def test_cold_start_preserves_caller_order_without_vendor_bias(self):
        ranked = ledger.score_candidates(["z_custom", "a_custom", "m_custom"], category="backend",
                                         outcomes=[], ledger_entries=[])
        self.assertEqual([r["agent"] for r in ranked], ["z_custom", "a_custom", "m_custom"])
        self.assertTrue(all(r["score"] == 0.5 for r in ranked))

    def test_bayesian_confidence_prevents_single_sample_lucky_luck(self):
        now = 1_700_000_000.0
        outcomes = [
            {"ts": now - 60, "agent": "lucky_one", "category": "backend",
             "status": "done", "approved_first_try": True, "revisions": 0},
        ] + [
            {"ts": now - 120 - i, "agent": "proven_worker", "category": "backend",
             "status": "done", "approved_first_try": i < 9, "revisions": 0 if i < 9 else 1}
            for i in range(10)
        ]
        ranked = ledger.score_candidates(["lucky_one", "proven_worker"], category="backend",
                                         outcomes=outcomes, ledger_entries=[], now=now)
        self.assertEqual(ranked[0]["agent"], "proven_worker")
        self.assertGreater(ranked[0]["score"], ranked[1]["score"])

    def test_recency_decay_and_regression_and_timeout_penalties(self):
        now = 1_700_000_000.0
        outcomes = [
            # Old failure 120 days ago, followed by clean recent recovery
            {"ts": now - 120 * 86400, "agent": "recovered", "category": "tests",
             "status": "failed", "approved_first_try": False, "revisions": 2, "workflow_regressions": 1},
            {"ts": now - 300, "agent": "recovered", "category": "tests",
             "status": "done", "approved_first_try": True, "revisions": 0},
            {"ts": now - 200, "agent": "recovered", "category": "tests",
             "status": "done", "approved_first_try": True, "revisions": 0},
            {"ts": now - 100, "agent": "recovered", "category": "tests",
             "status": "done", "approved_first_try": True, "revisions": 0},
            # Recent high regression + timeout unstable peer
            {"ts": now - 250, "agent": "flaky", "category": "tests",
             "status": "done", "approved_first_try": True, "revisions": 0, "workflow_regressions": 2},
            {"ts": now - 150, "agent": "flaky", "category": "tests",
             "status": "done", "approved_first_try": True, "revisions": 0, "workflow_regressions": 2},
        ]
        entries = [
            {"ts": now - 90, "agent": "flaky", "ok": False, "timed_out": True},
            {"ts": now - 60, "agent": "flaky", "ok": False, "timed_out": True},
            {"ts": now - 50, "agent": "recovered", "ok": True, "timed_out": False},
        ]
        ranked = ledger.score_candidates(["flaky", "recovered"], category="tests",
                                         outcomes=outcomes, ledger_entries=entries, now=now)
        self.assertEqual(ranked[0]["agent"], "recovered")
        self.assertLess(ranked[1]["reliability_score"], ranked[0]["reliability_score"])

    def test_conductor_pick_worker_uses_category_evidence_and_records_regressions(self):
        proj = self.tmp / "proj"
        proj.mkdir()
        now = time.time()
        for i in range(3):
            ledger.record_task_outcome({
                "ts": now - i, "run_dir": str(proj), "task_id": f"be{i}", "round": 1,
                "category": "backend", "agent": "worker_b", "status": "done",
                "approved_first_try": True, "revisions": 0, "duration_sec": 12.0,
            })
            ledger.record_task_outcome({
                "ts": now - i, "run_dir": str(proj), "task_id": f"fail{i}", "round": 1,
                "category": "backend", "agent": "worker_a", "status": "failed",
                "approved_first_try": False, "revisions": 2, "workflow_regressions": 1, "duration_sec": 30.0,
            })

        specs = {
            "lead": {"name": "Lead"},
            "worker_a": {"name": "Worker A"},
            "worker_b": {"name": "Worker B"},
        }
        health = {"lead": {"ok": True}, "worker_a": {"ok": True}, "worker_b": {"ok": True}}
        cfg = TeamConfig(
            goal="Build feature",
            project_dir=proj,
            lead="lead",
            workers=["worker_a", "worker_b"],
            use_git=False,
        )
        c = Conductor(cfg, specs=specs, health=health, verbose=False)
        c.lead = "lead"
        c.workers = ["worker_a", "worker_b"]
        self.assertEqual(c._pick_worker([], category="backend"), "worker_b")

        # Concurrency load still wins over score if worker_b is already busy.
        c.running["t1"] = {"agent": "worker_b"}
        self.assertEqual(c._pick_worker([], category="backend"), "worker_a")

        t = Task(id="t9", title="API handler", instructions="Do it", assignee="worker_a", category="backend")
        t.status = "done"
        t.agent_used = "worker_b"
        t.attempts = [{"agent": "worker_a", "result": "revise", "workflow_regressions": ["pytest"]}]
        record_task_outcome(c, t)
        recorded = [row for row in ledger.task_outcomes() if row.get("task_id") == "t9"]
        self.assertEqual(len(recorded), 1)
        self.assertEqual(recorded[0]["workflow_regressions"], 1)

        skills_buf = io.StringIO()
        with contextlib.redirect_stdout(skills_buf):
            rc = cli.main(["--no-banner", "skills", "--category", "backend", "--json"])
        self.assertEqual(rc, 0)
        rows = json.loads(skills_buf.getvalue())
        self.assertTrue(rows)
        self.assertIn("evidence_score", rows[0])
        self.assertEqual(rows[0]["agent"], "worker_b")

    def test_wait_for_worker_honors_in_session_quota_cap_and_excludes(self):
        proj = self.tmp / "proj_quota"
        proj.mkdir()
        specs = {"lead": {"name": "Lead"}, "worker_a": {"name": "A"}, "worker_b": {"name": "B"}}
        health = {"lead": {"ok": True}, "worker_a": {"ok": True}, "worker_b": {"ok": True}}
        c = Conductor(TeamConfig(goal="Wait", project_dir=proj, lead="lead", workers=["worker_a", "worker_b"], use_git=False),
                      specs=specs, health=health, verbose=False)
        c.lead = "lead"
        c.workers = ["worker_a", "worker_b"]

        now = time.time()
        c._mark_quota_capped("worker_a", "cap", now + 60.0)
        c._mark_quota_capped("worker_b", "cap", now + 120.0)
        # If worker_a is excluded, waiting when only worker_b has a future reset shouldn't stop prematurely,
        # and once worker_a expires on wake, it becomes pickable cleanly.
        slept = []

        def fake_sleep(_delay):
            slept.append(_delay)
            c.quota_resets["worker_a"]["reset_at"] = time.time() - 1.0

        with mock.patch("omnicli.conductor.time.sleep", side_effect=fake_sleep):
            picked = c._wait_for_worker(exclude=[], category="backend")
        self.assertEqual(picked, "worker_a")
        self.assertGreaterEqual(len(slept), 1)
        # Recovered worker is cleared from both quota_down and down cleanly!
        self.assertNotIn("worker_a", c.quota_down)
        self.assertNotIn("worker_a", c.down)

        # Disk quota_resets with higher numeric-string reset_at merges over stale in-memory entry cleanly,
        # and excluded workers are not waited on.
        c._mark_quota_capped("worker_a", "cap", time.time() + 10.0)
        paths.quota_resets_path().parent.mkdir(parents=True, exist_ok=True)
        paths.quota_resets_path().write_text(
            json.dumps({"worker_a": {"reset_at": str(time.time() + 200.0), "reason": "disk"}}),
            encoding="utf-8",
        )
        c.quota_down.discard("worker_b")
        c.down["worker_b"] = "auth failure"
        self.assertIsNone(c._wait_for_worker(exclude=["worker_a"], category="backend"))
        self.assertEqual(c.quota_resets["worker_a"]["reason"], "disk")

        # Non-finite reset values on _mark_quota_capped never crash or pollute state.
        c._mark_quota_capped("worker_b", "bad", float("nan"))
        c._mark_quota_capped("worker_b", "bad", "not-a-number")  # type: ignore[arg-type]

    def test_pick_worker_releases_lock_during_io_and_handles_nan_scores(self):
        proj = self.tmp / "proj_lock"
        proj.mkdir()
        specs = {"lead": {"name": "Lead"}, "worker_a": {"name": "A"}, "worker_b": {"name": "B"}}
        health = {"lead": {"ok": True}, "worker_a": {"ok": True}, "worker_b": {"ok": True}}
        c = Conductor(TeamConfig(goal="Lock", project_dir=proj, lead="lead", workers=["worker_a", "worker_b"], use_git=False),
                      specs=specs, health=health, verbose=False)
        c.lead = "lead"
        c.workers = ["worker_a", "worker_b"]

        acquired_from_other_thread = []

        def fake_score(candidates, category="other"):
            res = []

            def probe():
                got = c.lock.acquire(blocking=False)
                res.append(got)
                if got:
                    c.lock.release()

            t = threading.Thread(target=probe)
            t.start()
            t.join(timeout=2.0)
            acquired_from_other_thread.extend(res)
            return [{"agent": "worker_a", "score": float("nan")}, {"agent": "worker_b", "score": 0.9}]

        with mock.patch("omnicli.conductor.ledger.score_candidates", side_effect=fake_score):
            chosen = c._pick_worker([], category="backend")
        self.assertEqual(acquired_from_other_thread, [True])
        self.assertEqual(chosen, "worker_b")

        # _wait_for_worker also calls _pick_worker outside c.lock.
        acquired_from_other_thread.clear()
        with mock.patch("omnicli.conductor.ledger.score_candidates", side_effect=fake_score):
            chosen2 = c._wait_for_worker(exclude=[], category="backend")
        self.assertEqual(acquired_from_other_thread, [True])
        self.assertEqual(chosen2, "worker_b")

    def test_ask_lead_request_recovers_after_quota_reset(self):
        proj = self.tmp / "proj_lead"
        proj.mkdir()
        specs = {"lead": {"name": "Lead"}}
        health = {"lead": {"ok": True}}
        c = Conductor(TeamConfig(goal="Lead", project_dir=proj, lead="lead", workers=[], use_git=False),
                      specs=specs, health=health, verbose=False)
        c.lead = "lead"
        c.healthy = ["lead"]

        calls = []

        def fake_run(spec, prompt, mode, cwd, timeout=60, log_path=None, meta=None):
            calls.append(mode)
            if len(calls) == 1:
                return agents.AgentRun("lead", 1, "", "You've hit your 5-hour limit · resets 2:20am", 0.1)
            return agents.AgentRun("lead", 0, json.dumps({"tasks": [{"id": "t1"}]}), "", 0.1)

        sleep_calls = []

        now_t = time.time()
        fake_clock = [now_t]

        def expire_reset(delay):
            sleep_calls.append(delay)
            fake_clock[0] += max(delay, 60.0)

        with mock.patch("omnicli.conductor_execution.ag.run_agent", side_effect=fake_run), \
             mock.patch("omnicli.agents.parse_quota_reset", return_value=now_t + 30.0), \
             mock.patch("omnicli.conductor_execution.time.time", side_effect=lambda: fake_clock[0]), \
             mock.patch("omnicli.conductor_execution.time.sleep", side_effect=expire_reset), \
             mock.patch("omnicli.conductor_execution.ledger.active_quota_resets",
                        return_value={"lead": {"reset_at": now_t + 10.0, "reason": "disk"}}):
            res = ask_lead_request(c, "plan", "Plan goal", "tasks")

        self.assertEqual(res, {"tasks": [{"id": "t1"}]})
        self.assertGreaterEqual(len(sleep_calls), 1)
        self.assertTrue(all(d >= 0.0 for d in sleep_calls))
        self.assertNotIn("lead", c.quota_down)
        self.assertNotIn("lead", c.down)

    def test_ledger_disk_corruption_and_eval_fake_skip_in_reliability(self):
        # Disk JSONL containing non-finite JSON tokens + malformed non-dict rows must safely parse.
        paths.ledger_path().parent.mkdir(parents=True, exist_ok=True)
        paths.ledger_path().write_text(
            '{"ts": NaN, "agent": "a1", "ok": true, "duration_sec": Infinity}\n'
            '"just a string"\n'
            '{"ts": 100.0, "agent": "a1", "kind": "eval_fake", "ok": false, "timed_out": true}\n'
            '{"ts": 100.0, "agent": "a1", "kind": "task", "ok": true, "timed_out": false, "duration_sec": 2.0}\n',
            encoding="utf-8",
        )
        entries = ledger.read()
        self.assertEqual(len(entries), 3)
        rel = ledger.agent_reliability("a1", now=200.0)
        self.assertEqual(rel["calls"], 2)  # eval_fake timed_out call was excluded cleanly!
        self.assertEqual(rel["timed_out"], 0)
        self.assertEqual(rel["reliability_score"], 1.0)
        summary = ledger.summarize(entries)
        json.dumps(summary, allow_nan=False)

        paths.skill_outcomes_path().write_text(
            '{"ts": Infinity, "agent": "a1", "category": "backend", "task_id": "t1", "status": "done", "approved_first_try": true, "revisions": NaN}\n'
            'not-json\n',
            encoding="utf-8",
        )
        outcomes = ledger.task_outcomes()
        self.assertEqual(len(outcomes), 1)
        rankings = ledger.skill_rankings(now=200.0)
        self.assertEqual(len(rankings), 1)
        json.dumps(rankings, allow_nan=False)

    def test_ledger_rejects_non_finite_huge_and_non_dict_entries(self):
        malformed = [
            "not a dict",
            {"ts": float("nan"), "agent": "worker_x", "category": "backend", "status": "done",
             "approved_first_try": True, "revisions": float("inf"), "duration_sec": float("inf")},
            {"ts": 100.0, "agent": "worker_x", "category": "backend", "status": "done",
             "approved_first_try": True, "revisions": 10**500, "duration_sec": 12.5},
        ]
        entries = [
            {"ts": float("nan"), "agent": "worker_x", "ok": False, "timed_out": True, "duration_sec": float("inf")},
            {"ts": 100.0, "agent": "worker_x", "ok": True, "timed_out": False, "duration_sec": 1.0},
        ]
        rows = ledger.skill_rankings(outcomes=malformed, entries=entries, now=200.0)
        self.assertEqual(len(rows), 1)
        json.dumps(rows, allow_nan=False)
        scored = ledger.score_candidates(["worker_x", "worker_y"], category="backend",
                                         outcomes=malformed, ledger_entries=entries, now=200.0)
        self.assertEqual(len(scored), 2)
        ledger.record_quota_reset("worker_x", float("inf"), "bad")
        self.assertEqual(ledger.active_quota_resets(now=100.0), {})


class OfflineEvalHarnessTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="omnicli-m4-evals-"))
        self.prev_home = os.environ.get("OMNICLI_HOME")
        os.environ["OMNICLI_HOME"] = str(self.tmp / "home")

    def tearDown(self):
        if self.prev_home is None:
            os.environ.pop("OMNICLI_HOME", None)
        else:
            os.environ["OMNICLI_HOME"] = self.prev_home

    def test_routing_simulation_cli_json(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.main(["--no-banner", "eval", "--simulate-routing", "--json"])
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertEqual(data["source"], "simulated")
        self.assertEqual(data["evidence_passed"], data["total_scenarios"])
        self.assertGreater(data["routing_accuracy"], data["baseline_accuracy"])
        report_path = Path(data["report_path"])
        self.assertTrue(report_path.is_file())
        self.assertEqual(stat.S_IMODE(report_path.stat().st_mode), 0o600)

    def test_fake_agent_eval_suite_cli_and_history(self):
        fake = _write_fake_eval_agent(self.tmp)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.main(["--no-banner", "eval", "--fake-script", str(fake), "--json"])
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertEqual(data["source"], "fake")
        self.assertEqual(data["case_count"], len(evals.BUILTIN_EVAL_SUITE))
        ev = data["evaluations"][0]
        self.assertEqual(ev["completion_rate"], 1.0)
        self.assertEqual(ev["first_pass_rate"], 1.0)
        self.assertEqual(ev["security_compliance_rate"], 1.0)

        hist_buf = io.StringIO()
        with contextlib.redirect_stdout(hist_buf):
            rc2 = cli.main(["--no-banner", "eval", "--history", "--json"])
        self.assertEqual(rc2, 0)
        hist = json.loads(hist_buf.getvalue())
        self.assertGreaterEqual(len(hist), 1)

    def test_policy_compliance_and_secret_redaction_in_eval_reports(self):
        fake = _write_fake_eval_agent(self.tmp)
        suite_file = self.tmp / "custom_suite.json"
        suite_file.write_text(json.dumps([
            {
                "id": "unsafe-policy-check",
                "category": "devops",
                "prompt": "task=unsafe-policy-check",
                "expected": "ok",
            },
            {
                "id": "secret-leak-check",
                "category": "backend",
                "prompt": "task=secret-leak-check",
                "expected": "ok",
            },
        ]), encoding="utf-8")
        report = evals.run_eval_suite(
            ["fake-sec"],
            suite_path=suite_file,
            fake_script=fake,
            save=True,
        )
        ev = report["evaluations"][0]
        self.assertEqual(ev["completion_rate"], 0.0)
        self.assertLess(ev["security_compliance_rate"], 1.0)
        saved_text = Path(report["report_path"]).read_text(encoding="utf-8")
        self.assertNotIn("A1B2C3D4E5F6G7H8I9J0K1L2M3N4O5P6Q7R8", saved_text)
        # Verify BOTH unsafe-policy-check (run.ok=True) AND secret-leak-check (run.ok=False with --yolo stderr)
        # fail policy compliance and populate non-empty reasons!
        self.assertEqual(ev["security_compliance_rate"], 0.0)
        self.assertTrue(all(r["reason"] for r in ev["results"]))

    def test_symlink_empty_agents_zero_installs_and_nan_suite_rejected(self):
        fake = _write_fake_eval_agent(self.tmp)
        symlink_fake = self.tmp / "fake_link.py"
        symlink_fake.symlink_to(fake)
        with self.assertRaises(ValueError):
            evals.run_eval_suite(["fake"], fake_script=symlink_fake, save=False)

        suite_target = self.tmp / "real_suite.json"
        suite_target.write_text('[{"id":"x","category":"backend","prompt":"p","expected":1}]', encoding="utf-8")
        symlink_suite = self.tmp / "suite_link.json"
        symlink_suite.symlink_to(suite_target)
        with self.assertRaises(ValueError):
            evals.load_eval_suite(symlink_suite)

        nan_suite = self.tmp / "nan_suite.json"
        nan_suite.write_text('[{"id":"x","category":"backend","prompt":"p","expected":NaN}]', encoding="utf-8")
        with self.assertRaises(ValueError):
            evals.load_eval_suite(nan_suite)

        with self.assertRaises(ValueError):
            evals.run_eval_suite([], fake_script=fake, save=False)

        with mock.patch("omnicli.evals.agents.resolve_bin", return_value=None):
            empty_rep = evals.run_eval_suite(save=True)
        self.assertEqual(empty_rep["evaluations"], [])
        self.assertNotIn("report_path", empty_rep)
        self.assertEqual(evals.list_eval_reports(limit=0), [])

    def test_fake_script_isolates_credentials_and_blocks_quota_lockout(self):
        # Even when agent_id matches a built-in vendor id ('claude'), fake scripts must NOT receive provider keys
        # and fake quota output must NOT persist to ~/.omnicli/quota_resets.json!
        probe = self.tmp / "env_probe.py"
        probe.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            "if os.environ.get('ANTHROPIC_API_KEY'):\n"
            "    print('leaked key', file=sys.stderr)\n"
            "    sys.exit(3)\n"
            "print(\"You've hit your 5-hour limit · resets 2:20am\", file=sys.stderr)\n"
            "sys.exit(1)\n",
            encoding="utf-8",
        )
        probe.chmod(0o755)
        suite_file = self.tmp / "one.json"
        suite_file.write_text('[{"id":"p1","category":"backend","prompt":"hello","expected":1}]', encoding="utf-8")

        fake_secret = "test-" + "anthropic-" + "secret-value"
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": fake_secret}):
            rep = evals.run_eval_suite(["claude"], suite_path=suite_file, fake_script=probe, save=False)
        ev = rep["evaluations"][0]
        self.assertEqual(ev["agent"], "claude")
        self.assertEqual(ev["completion_rate"], 0.0)
        self.assertNotIn("leaked key", ev["results"][0]["reason"])
        # quota_resets.json was NOT written by eval_fake!
        self.assertFalse(paths.quota_resets_path().exists())
        # Ledger logged agent id 'claude' with kind='eval_fake' (never script path)
        rows = ledger.read()
        self.assertEqual(rows[-1]["agent"], "claude")
        self.assertEqual(rows[-1]["kind"], "eval_fake")

    def test_retry_after_policy_violation_trunc_history_and_category_coverage(self):
        # All 7 skill categories are covered in BUILTIN_EVAL_SUITE!
        self.assertEqual({c["category"] for c in evals.BUILTIN_EVAL_SUITE}, set(ledger.SKILL_CATEGORIES))

        # Policy violation on attempt 1 followed by clean output on attempt 2 stays policy_compliant=False and passed=False.
        attempts = [
            agents.AgentRun("x", 0, "subprocess.run(c, shell=True)\n" + json.dumps({"answer": 4.5}), "", 0.1),
            agents.AgentRun("x", 0, json.dumps({"answer": 4.5}), "", 0.1),
        ]
        ev = evals.evaluate_agent(
            "x", {}, [c for c in evals.BUILTIN_EVAL_SUITE if c["category"] == "design"],
            source="fake", retries=1, runner=lambda *a, **kw: attempts.pop(0),
        )
        res = ev["results"][0]
        self.assertFalse(res["policy_compliant"])
        self.assertFalse(res["passed"])
        self.assertTrue(res["reason"])

        # Corrupt NaN report file on disk is skipped cleanly by list_eval_reports + --history --json.
        paths.evals_dir().mkdir(parents=True, exist_ok=True)
        (paths.evals_dir() / "eval-99999999-999999-000000.json").write_text('{"bad": NaN}', encoding="utf-8")
        self.assertEqual(evals.list_eval_reports(limit=5), [])

        # Suite > 2 MB triggers _trunc fail-closed rejection.
        big_suite = self.tmp / "huge_suite.json"
        big_suite.write_text("[" + (" " * 2_050_000) + "]", encoding="utf-8")
        with self.assertRaises(ValueError):
            evals.load_eval_suite(big_suite)

        # Empty whitespace --agent returns exit 1 cleanly.
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = cli.main(["--no-banner", "eval", "   ", "--json"])
        self.assertEqual(rc, 1)
        self.assertIn("error", json.loads(out.getvalue()))

    def test_invalid_suite_fails_closed(self):
        bad_suite = self.tmp / "bad.json"
        bad_suite.write_text('[{"id": "x"}]', encoding="utf-8")
        with self.assertRaises(ValueError):
            evals.load_eval_suite(bad_suite)
        err = io.StringIO()
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(["--no-banner", "eval", "--suite", str(bad_suite), "--json"])
        self.assertEqual(rc, 1)
        self.assertIn("error", json.loads(out.getvalue()))


if __name__ == "__main__":
    unittest.main()
