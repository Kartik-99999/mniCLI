"""Regression tests for M3 modular decomposition, facade parity, and plugin isolation."""

import os
import tempfile

os.environ["OMNICLI_HOME"] = tempfile.mkdtemp(prefix="omnicli-arch-test-")

import argparse
import importlib
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from omnicli import conductor  # noqa: E402
from omnicli.commands import (  # noqa: E402
    COMMAND_MODULES,
    chat,
    command_names,
    doctor,
    export,
    logs,
    register_all,
    status,
)


class TestModularFacades(unittest.TestCase):
    def test_private_helper_submodules_not_registered_as_commands(self):
        for name in COMMAND_MODULES:
            self.assertFalse(name.startswith("_"), f"Private helper {name} must not be in COMMAND_MODULES")
        parser = argparse.ArgumentParser(prog="omnicli")
        sub = parser.add_subparsers(dest="subcommand")
        registered = register_all(sub)
        names = command_names()
        self.assertEqual(registered, names)
        for forbidden in ("_chat_prompt", "_chat_tui", "_doctor_checks", "_export_gather",
                          "_export_md", "_export_html", "_logs_parse", "_logs_view",
                          "_status_snapshot", "_status_render"):
            self.assertNotIn(forbidden, names)

    def test_all_exported_symbols_resolve_on_facades(self):
        for mod in (conductor, chat, export, doctor, status, logs):
            exported = getattr(mod, "__all__", [])
            self.assertTrue(exported, f"{mod.__name__} missing __all__")
            for sym in exported:
                self.assertTrue(hasattr(mod, sym), f"{mod.__name__} missing re-exported symbol {sym}")

    def test_doctor_facade_hooks_honor_monkeypatches(self):
        with mock.patch.object(doctor, "_which", return_value=None):
            res = doctor.check_git()
        self.assertEqual(res.status, doctor.WARN)
        with mock.patch.object(doctor, "_tool_report", return_value=(["python3"], [])):
            tools_res = doctor.check_dev_tools()
        self.assertEqual(tools_res.status, doctor.PASS)
        with mock.patch.object(doctor, "_which", return_value="/usr/bin/git"), \
                mock.patch.object(doctor, "_capture", return_value=(0, "git version 2.99.0", "")):
            git_ok = doctor.check_git()
        self.assertIn("2.99.0", git_ok.detail)
        with mock.patch.object(doctor, "shutil") as fake_shutil:
            fake_shutil.disk_usage.return_value = mock.Mock(free=10 * 1024 ** 3)
            disk_ok = doctor.check_disk_space()
        self.assertEqual(disk_ok.status, doctor.PASS)
        with mock.patch.object(doctor, "_agent_version", return_value="9.9.9"):
            self.assertEqual(doctor._versions({"claude": "/bin/claude"}), {"claude": "9.9.9"})

    def test_office_shares_status_facade_and_runs_binding(self):
        office = importlib.import_module("omnicli.commands.office")
        self.assertIs(office.status, status)
        self.assertTrue(hasattr(office.status, "runs"))
        with mock.patch("omnicli.commands.office.status.resolve_run", return_value=(None, "custom miss")):
            found, msg = office.status.resolve_run("anything")
        self.assertIsNone(found)
        self.assertEqual(msg, "custom miss")

    def test_conductor_available_tools_and_human_add_dir_guard(self):
        with mock.patch("omnicli.conductor.tool_report", return_value=(["git", "python3"], ["pytest"])):
            self.assertEqual(conductor.available_tools(), ["git", "python3"])
        line, warnings = conductor.build_agent_options_summary(
            {"claude": {"_model": "sonnet", "add_dir_args": ["--add-dir"]}},
            "claude", ["claude", "human"], ["/tmp/extra"], Path("/tmp"),
        )
        self.assertIn("claude", line)
        self.assertEqual(warnings, [])

    def test_lazy_imports_on_cli_and_submodules(self):
        code = (
            "import sys; import omnicli.cli; import omnicli.commands.status; "
            "import omnicli.commands.logs; import omnicli.commands.export; "
            "assert 'omnicli.conductor' not in sys.modules"
        )
        repo_root = str(Path(__file__).resolve().parent.parent)
        proc = subprocess.run([sys.executable, "-c", code], cwd=repo_root, capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)


if __name__ == "__main__":
    unittest.main()
