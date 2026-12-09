"""Regression tests for Milestone M8: UX, accessibility, branding, UI dynamic color, and PEP 621/legacy packaging."""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


class TestM8CliUxAndJson(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="omnicli-m8-")).resolve()
        self.old_home = os.environ.get("OMNICLI_HOME")
        os.environ["OMNICLI_HOME"] = str(self.tmp / "home")

    def tearDown(self):
        if self.old_home is None:
            os.environ.pop("OMNICLI_HOME", None)
        else:
            os.environ["OMNICLI_HOME"] = self.old_home
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_module_entrypoint_and_short_version_flag(self):
        from omnicli import __version__, cli
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = cli.main(["--no-banner", "-V"])
        self.assertEqual(rc, 0)
        self.assertEqual(out.getvalue().strip(), f"omnicli v{__version__}")

        proc = subprocess.run(
            [sys.executable, "-m", "omnicli", "--version"],
            cwd=str(REPO_ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), f"omnicli v{__version__}")

    def test_help_command_epilog_and_unknown_non_path_command(self):
        from omnicli import cli
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc_help = cli.main(["help"])
        self.assertEqual(rc_help, 0)
        self.assertIn("COMMAND", out.getvalue())
        self.assertIn("examples:", out.getvalue())

        out2, err2 = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out2), contextlib.redirect_stderr(err2):
            rc_sub = cli.main(["help", "office"])
        self.assertEqual(rc_sub, 0)
        self.assertIn("--no-browser", out2.getvalue())

        out3, err3 = io.StringIO(), io.StringIO()
        with mock.patch("omnicli.engine.ExecutionEngine") as fake_eng, \
                contextlib.redirect_stdout(out3), contextlib.redirect_stderr(err3):
            rc_bad = cli.main(["xyzzynonexistentcmd"])
        self.assertEqual(rc_bad, 2)
        self.assertEqual(out3.getvalue(), "")
        self.assertIn("Unknown command: xyzzynonexistentcmd", err3.getvalue())
        fake_eng.assert_not_called()

        # Close-match typo with --json keeps stdout empty and writes suggestion to stderr
        out4, err4 = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out4), contextlib.redirect_stderr(err4):
            rc_typo = cli.main(["statu", "--json"])
        self.assertEqual(rc_typo, 2)
        self.assertEqual(out4.getvalue(), "")
        self.assertIn("Did you mean: omnicli status --json", err4.getvalue())

        # Unknown help topic rejects loudly rather than hiding behind top-level help
        out5, err5 = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out5), contextlib.redirect_stderr(err5):
            rc_hbad = cli.main(["help", "notarealcommand"])
        self.assertEqual(rc_hbad, 2)
        self.assertEqual(out5.getvalue(), "")
        self.assertIn("Unknown help topic: notarealcommand", err5.getvalue())

    def test_team_json_errors_keep_stdout_strictly_valid_json(self):
        from omnicli import cli
        for argv in (["--no-banner", "team", "--json"], ["--no-banner", "team", "-c", "--json"]):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = cli.main(argv)
            self.assertEqual(rc, 1)
            payload = json.loads(out.getvalue().strip())
            self.assertFalse(payload["complete"])
            self.assertEqual(payload["exit_code"], 1)
            self.assertTrue(err.getvalue().strip())

    def test_tty_banner_suppressed_for_non_standard_json_subcommands(self):
        from omnicli import cli

        class _TTYStringIO(io.StringIO):
            def isatty(self) -> bool:
                return True

        # Positive control: non-JSON TTY invocation calls cli.print_banner once
        pos_out = _TTYStringIO()
        with mock.patch("omnicli.cli.print_banner") as banner_fn, \
                contextlib.redirect_stdout(pos_out), contextlib.redirect_stderr(io.StringIO()):
            cli.main(["config"])
        banner_fn.assert_called_once()

        # Negative controls: JSON commands under a real TTY must suppress the banner
        for argv in (
            ["config", "--json"],
            ["export", "--format", "json"],
            ["budget"],
            ["profiles", "show", "missing"],
        ):
            out, err = _TTYStringIO(), io.StringIO()
            with mock.patch("omnicli.cli.print_banner") as banner_fn, \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                cli.main(argv)
            banner_fn.assert_not_called()
            self.assertNotIn("Universal CLI Orchestrator", out.getvalue())

    def test_dynamic_no_color_force_color_and_panel_ansi_alignment(self):
        from omnicli import ui
        with mock.patch.dict(os.environ, {"NO_COLOR": "1", "FORCE_COLOR": "1"}, clear=False):
            self.assertFalse(ui.use_color())
            self.assertEqual(ui.colorize("hi", ui.Colors.BRIGHT_RED), "hi")
            self.assertNotIn("\x1b[", ui.badge("warn"))

        with mock.patch.dict(os.environ, {"FORCE_COLOR": "1"}, clear=False):
            os.environ.pop("NO_COLOR", None)
            with mock.patch.object(ui, "USE_COLOR", ui._IMPORT_USE_COLOR):
                buf = io.StringIO()
                self.assertTrue(ui.use_color(buf))
                colored = ui.colorize("ok", ui.Colors.BRIGHT_GREEN, stream=buf)
                self.assertIn("\x1b[", colored)

        out = io.StringIO()
        with mock.patch.dict(os.environ, {"FORCE_COLOR": "1"}, clear=False):
            os.environ.pop("NO_COLOR", None)
            with mock.patch.object(ui, "USE_COLOR", ui._IMPORT_USE_COLOR), \
                    contextlib.redirect_stdout(out):
                ui.print_panel(ui.c_bold("Styled content") + "\n" + ("X" * 115), title="Very Long Title " * 8)
        panel_lines = [ln for ln in out.getvalue().splitlines() if ln.strip()]
        self.assertIn("\x1b[", out.getvalue())
        widths = {ui.visible_len(ln) for ln in panel_lines}
        self.assertEqual(len(widths), 1, panel_lines)

    def test_ai_ensemble_uses_canonical_omnicli_branding(self):
        from omnicli import ai_ensemble
        proj = self.tmp / "ens"
        proj.mkdir()
        runs = self.tmp / "runs"
        runs.mkdir()
        (runs / "muse_audit.stdout").write_text("header\n", encoding="utf-8")
        (runs / "codex_doctor.stdout").write_text("16 ok\n", encoding="utf-8")
        (runs / "agy_probe.stdout").write_text("1.5.18\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"OMNICLI_RUN_DIR": str(runs)}):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                ai_ensemble.synthesize(str(proj))
        report = (proj / "AI_TRIO_REPORT.md").read_text(encoding="utf-8")
        self.assertIn("**Orchestrator:** OmniCLI", report)
        self.assertNotIn("(cliconnect)", report)


class TestM8OfficeAccessibilityAndPackaging(unittest.TestCase):
    def test_office_accessibility_landmarks_contrast_and_banner_states(self):
        from omnicli.commands import office
        html = office.OFFICE_HTML
        self.assertIn('<main id="main">', html)
        self.assertIn('id="phase" role="status" aria-live="polite"', html)
        self.assertNotIn('class="bar" aria-live', html)
        self.assertNotIn('id="roster" aria-live', html)
        self.assertIn('id="banner" role="alert" hidden', html)
        self.assertIn('id="pause-btn" aria-pressed="false"', html)
        self.assertIn('<label class="pill" for="scene">', html)
        for token in (
            "--working-ink:",
            "--reviewing-ink:",
            "--waiting-ink:",
            "--free-ink:",
            "--blocked-ink:",
            ":focus-visible",
            "contrastInk",
            "lastRosterKey",
            "openDetails",
            "hashchange",
            "visibilitychange",
            "Retry now",
            "minmax(min(100%, 240px), 1fr)",
        ):
            self.assertIn(token, html)

        # handler tolerates webbrowser failure gracefully instead of crashing
        proj = Path(tempfile.mkdtemp(prefix="omnicli-off-")).resolve()
        try:
            (proj / ".omnicli" / "team").mkdir(parents=True)
            (proj / ".omnicli" / "team" / "state.json").write_text(
                json.dumps({"version": 1, "goal": "g", "phase": "complete", "lead": "claude", "workers": [], "tasks": []}),
                encoding="utf-8",
            )
            fake_server = mock.MagicMock()
            fake_server.server_address = ("127.0.0.1", 8765)
            fake_server.serve_forever.side_effect = KeyboardInterrupt()
            err = io.StringIO()
            with mock.patch.object(office, "ThreadingHTTPServer", return_value=fake_server), \
                    mock.patch.object(office.webbrowser, "open", side_effect=office.webbrowser.Error("headless")), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
                rc = office.handler(argparse.Namespace(port=0, ref=None, dir=str(proj), no_browser=False))
            self.assertEqual(rc, 0)
            self.assertIn("could not open browser automatically", err.getvalue())
            fake_server.server_close.assert_called_once()
        finally:
            shutil.rmtree(proj, ignore_errors=True)

    def test_setup_py_dual_pep621_and_legacy_setuptools_behavior(self):
        fake_mod = type(sys)("setuptools")
        fake_mod.__version__ = "68.2.0"
        calls = []
        fake_mod.setup = lambda **kw: calls.append(("modern", kw))
        fake_mod.find_packages = lambda include=None: ["omnicli", "omnicli.commands"]
        with mock.patch.dict(sys.modules, {"setuptools": fake_mod}):
            spec = importlib.util.spec_from_file_location("test_setup_modern", REPO_ROOT / "setup.py")
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
        self.assertEqual(calls, [("modern", {})])

        calls.clear()
        fake_mod.__version__ = "58.0.4"
        with mock.patch.dict(sys.modules, {"setuptools": fake_mod}):
            spec = importlib.util.spec_from_file_location("test_setup_legacy", REPO_ROOT / "setup.py")
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
        self.assertEqual(len(calls), 1)
        kw = calls[0][1]
        self.assertEqual(kw["name"], "omnicli")
        self.assertEqual(kw["version"], "2.0.0")
        self.assertEqual(kw["package_data"], {"omnicli.commands": ["office_assets/*"]})
        self.assertEqual(sorted(kw["entry_points"]["console_scripts"]), ["cliconnect = omnicli.cli:main", "omnicli = omnicli.cli:main"])


if __name__ == "__main__":
    unittest.main()
