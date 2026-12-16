"""M9 hardening regression tests covering secondary file safety, finite usage metrics, and error routing."""

from __future__ import annotations

import argparse
import atexit
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import stat
import sys
import tempfile
import unittest
from unittest import mock

if "OMNICLI_HOME" not in os.environ:
    _M9_HOME = tempfile.mkdtemp(prefix="omnicli-m9-env-")
    os.environ["OMNICLI_HOME"] = _M9_HOME
    atexit.register(shutil.rmtree, _M9_HOME, True)

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from omnicli import ai_ensemble, paths, scanner, security  # noqa: E402
from omnicli.commands import _doctor_checks, arena, chat, config_cmd, profiles, sessions, usage, visual  # noqa: E402


class TestM9SecondaryHardening(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="omnicli-m9-case-")).resolve()
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.old_home = os.environ.get("OMNICLI_HOME")
        os.environ["OMNICLI_HOME"] = str(self.home)

    def tearDown(self):
        if self.old_home is None:
            os.environ.pop("OMNICLI_HOME", None)
        else:
            os.environ["OMNICLI_HOME"] = self.old_home
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_usage_build_report_and_json_handle_corrupt_durations_and_resets(self):
        ledger_file = paths.ledger_path()
        ledger_file.parent.mkdir(parents=True, exist_ok=True)
        rows = [
            {"ts": "not-a-num", "agent": "claude", "kind": "task", "ok": True, "duration_sec": "bad-float"},
            {"ts": float("nan"), "agent": "codex", "kind": "task", "ok": True, "duration_sec": "NaN"},
            {"ts": 1700000100.0, "agent": "muse", "kind": "task", "ok": False, "duration_sec": 2.5},
        ]
        # Write rows directly including raw corrupt tokens (JSON allows plain strings; also check numeric Inf/NaN via build_report)
        ledger_file.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        (paths.omni_home() / "quota_resets.json").write_text(
            json.dumps({"claude": {"reset_at": "NaN", "recorded_at": 1700000000.0}}),
            encoding="utf-8",
        )

        # Direct build_report resilience on corrupt non-finite types
        groups, totals = usage.build_report(rows, by="agent")
        self.assertEqual(totals["seconds"], 2.5)
        self.assertIsInstance(groups["muse"]["seconds"], float)

        # End-to-end JSON handler emits valid JSON with allow_nan=False
        out, err = io.StringIO(), io.StringIO()
        args = argparse.Namespace(days=None, since=None, by="agent", agent=None, run=None, dir=None, json=True, native=False)
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = usage.handler(args)
        self.assertEqual(rc, 0)
        parsed = json.loads(out.getvalue())
        self.assertEqual(parsed["totals"]["seconds"], 2.5)

    def test_ai_ensemble_redacts_secrets_enforces_0o600_and_refuses_symlinks(self):
        proj = self.tmp / "ens"
        proj.mkdir()
        runs = self.tmp / "runs"
        runs.mkdir()
        tok = "sk-" + "abcdefghij1234567890klmnop"
        (runs / "muse_audit.stdout").write_text(f"skill line\ntoken={tok}\n", encoding="utf-8")
        (runs / "codex_doctor.stdout").write_text("16 ok\n", encoding="utf-8")
        (runs / "agy_probe.stdout").write_text("1.5.18\n", encoding="utf-8")

        with mock.patch.dict(os.environ, {"OMNICLI_RUN_DIR": str(runs)}), \
                contextlib.redirect_stdout(io.StringIO()):
            ai_ensemble.synthesize(str(proj))

        md_path = proj / "AI_TRIO_REPORT.md"
        cfg_path = proj / "agent_ensemble_config.json"
        md_text = md_path.read_text(encoding="utf-8")
        self.assertNotIn(tok, md_text)
        self.assertIn("**Orchestrator:** OmniCLI", md_text)
        self.assertEqual(stat.S_IMODE(md_path.stat().st_mode) & 0o077, 0)
        self.assertEqual(stat.S_IMODE(cfg_path.stat().st_mode) & 0o077, 0)

        # Refuse symlinked output target
        victim = self.tmp / "victim.md"
        victim.write_text("untouched", encoding="utf-8")
        md_path.unlink()
        md_path.symlink_to(victim)
        with mock.patch.dict(os.environ, {"OMNICLI_RUN_DIR": str(runs)}), \
                contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(security.SecurityError):
                ai_ensemble.synthesize(str(proj))
        self.assertEqual(victim.read_text(encoding="utf-8"), "untouched")

    def test_doctor_visual_chat_and_cache_readers_reject_symlinks_and_set_perms(self):
        # 1. _doctor_checks._atomic_write_json sets 0o600 and refuses symlinks
        target_json = self.tmp / "doc_state.json"
        _doctor_checks._atomic_write_json(target_json, {"ok": True})
        self.assertEqual(stat.S_IMODE(target_json.stat().st_mode) & 0o077, 0)
        secret_file = self.tmp / "secret.json"
        secret_file.write_text('{"keep": 1}', encoding="utf-8")
        sym_json = self.tmp / "sym.json"
        sym_json.symlink_to(secret_file)
        with self.assertRaises(security.SecurityError):
            _doctor_checks._atomic_write_json(sym_json, {"pwn": True})
        self.assertEqual(secret_file.read_text(encoding="utf-8"), '{"keep": 1}')

        # check_settings & file_problems refuse symlinked config.json
        paths.settings_path().symlink_to(secret_file)
        res = _doctor_checks.check_settings({})
        self.assertEqual(res[0].status, _doctor_checks.FAIL)
        self.assertTrue(config_cmd.file_problems())

        # scanner _load_cache refuses symlinked inventory cache
        sc_cache = self.tmp / "inv.json"
        sc_cache.symlink_to(secret_file)
        sc = scanner.CliScanner(cache_path=sc_cache)
        self.assertEqual(sc.tools, {})

        # 2. visual default latest.png refuses symlinked screenshot path
        vproj = self.tmp / "vproj"
        shot_dir = vproj / ".omnicli" / "review" / "screenshots"
        shot_dir.mkdir(parents=True)
        outside = self.tmp / "outside.png"
        outside.write_bytes(b"orig")
        (shot_dir / "latest.png").symlink_to(outside)
        err = io.StringIO()
        vargs = argparse.Namespace(dir=str(vproj), output=None, wait=0, url=None, start_command=None, focus=None, lead=None)
        with contextlib.redirect_stderr(err):
            rc = visual.handler(vargs)
        self.assertEqual(rc, 2)
        self.assertIn("unsafe screenshot output path", err.getvalue())

        # 3. chat.take_images refuses symlinked image and copies regular files atomically at 0o600
        img_target = self.tmp / "real.png"
        img_target.write_bytes(b"\x89PNG data")
        img_sym = self.tmp / "shot.png"
        img_sym.symlink_to(img_target)
        s = chat.ChatSession(
            project=vproj,
            lead="alpha",
            specs={"alpha": {"id": "alpha", "bin": sys.executable}},
            health={"alpha": {"installed": True, "ok": True}},
            input_fn=lambda _: "",
            out=lambda _: None,
            interactive=False,
            office_mode="off",
        )
        txt_sym, stored_sym = s.take_images(f"look at {img_sym}")
        self.assertEqual(stored_sym, [])
        self.assertNotIn("[Image #", txt_sym)

        txt_real, stored_real = s.take_images(f"look at {img_target}")
        self.assertEqual(len(stored_real), 1)
        self.assertIn("[Image #1]", txt_real)
        self.assertEqual(stat.S_IMODE(Path(stored_real[0]).stat().st_mode) & 0o077, 0)

    def test_arena_replay_fork_and_profiles_route_errors_to_stderr(self):
        # profiles delete/use error -> stderr
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc_p = profiles.handler(argparse.Namespace(profile_action="use", name="missing_prof"))
        self.assertEqual(rc_p, 2)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("Profile error:", err.getvalue())

        # sessions replay & fork errors -> stderr
        for fn, args in (
            (sessions.handle_replay, argparse.Namespace(ref="nope", dir=None)),
            (sessions.handle_fork, argparse.Namespace(ref="nope", task="t1", agent="claude", dir=None)),
        ):
            out2, err2 = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out2), contextlib.redirect_stderr(err2):
                rc_s = fn(args)
            self.assertEqual(rc_s, 1)
            self.assertEqual(out2.getvalue(), "")
            self.assertIn("error:", err2.getvalue().lower())

        # arena symlink rename detection (3-token R100 record) & stderr error reporting
        with self.assertRaises(ValueError) as ctx:
            arena._reject_diff_symlinks(":100644 120000 a b R100\0old_link\0new_link\0")
        self.assertIn("new_link", str(ctx.exception))

        out3, err3 = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out3), contextlib.redirect_stderr(err3):
            rc_a = arena.handler(argparse.Namespace(ref="missing", task="t1", agents="claude,codex", lead=None))
        self.assertEqual(rc_a, 1)
        self.assertEqual(out3.getvalue(), "")
        self.assertIn("Arena error:", err3.getvalue())


if __name__ == "__main__":
    unittest.main()
