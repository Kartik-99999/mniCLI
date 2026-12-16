"""M6 targeted hardening coverage tests for budgets, storage, security, ledger, and agents."""

from __future__ import annotations

import atexit
import contextlib
import io
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest import mock

if "OMNICLI_HOME" not in os.environ:
    _INIT_HOME = tempfile.mkdtemp(prefix="omnicli-core-init-")
    os.environ["OMNICLI_HOME"] = _INIT_HOME
    atexit.register(shutil.rmtree, _INIT_HOME, ignore_errors=True)

from omnicli import agents, budgets, ledger, paths, security, storage


class TestBudgetsStorageSecurityLedger(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="omnicli-m6-core-"))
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

    def test_budgets_tampering_validation_and_corrupt_hmac_recovery(self):
        # Write and read signed budget control cleanly
        written = budgets.write_control(self.proj, {"max_calls": 10, "max_minutes": 5.5, "note": "ok"})
        self.assertEqual(written["max_calls"], 10)
        self.assertEqual(budgets.read_control(self.proj)["max_minutes"], 5.5)

        # Tampered HMAC or wrong types/ranges return empty or raise ValueError cleanly
        p = budgets.control_path(self.proj)
        p.write_text('{"max_calls": 99, "_sig": "deadbeef"}', encoding="utf-8")
        self.assertEqual(budgets.read_control(self.proj), {})
        p.unlink()
        self.assertEqual(budgets.read_control(self.proj), {})

        # Corrupt .budget_hmac key triggers fresh regeneration cleanly
        hmac_file = paths.omni_home() / ".budget_hmac"
        hmac_file.write_text("short", encoding="utf-8")
        written2 = budgets.write_control(self.proj, {"max_calls": 3})
        self.assertEqual(written2["max_calls"], 3)

        for bad in (
            {"max_calls": True},
            {"max_calls": -1},
            {"max_minutes": float("nan")},
            {"max_minutes": -0.5},
        ):
            with self.assertRaises(ValueError):
                budgets._sanitize_values(bad)

    def test_storage_quarantine_collisions_empty_and_non_dict(self):
        target = self.tmp / "state.json"
        self.assertIsNone(storage.quarantine_corrupt_file(target))

        # Symlink target must NOT be quarantined or read
        real_f = self.tmp / "real.json"
        real_f.write_text('{"ok": 1}', encoding="utf-8")
        link_f = self.tmp / "link.json"
        link_f.symlink_to(real_f)
        self.assertIsNone(storage.quarantine_corrupt_file(link_f))
        data, warn = storage.read_json_object(link_f)
        self.assertEqual(data, {})
        self.assertIn("refused unsafe file", warn)

        # Empty file returns {} cleanly with None warning
        target.write_text("   \n", encoding="utf-8")
        self.assertEqual(storage.read_json_object(target), ({}, None))

        # Non-dict JSON quarantines cleanly AND second collision uses -2 suffix
        stamp = "20261209-120000"
        with mock.patch("omnicli.storage.time.strftime", return_value=stamp):
            target.write_text("[1, 2, 3]", encoding="utf-8")
            d1, w1 = storage.read_json_object(target)
            self.assertEqual(d1, {})
            self.assertIn(".corrupt-", w1)

            target.write_text("{bad json", encoding="utf-8")
            d2, w2 = storage.read_json_object(target)
            self.assertEqual(d2, {})
            self.assertIn(f".corrupt-{stamp}-2", w2)

    def test_security_id_symlink_and_redact_structure_edges(self):
        with self.assertRaises(security.SecurityError):
            security.validate_safe_id(123)  # type: ignore[arg-type]
        self.assertEqual(security.sanitize_id_token("...", fallback="fb_1"), "fb_1")

        # Tuple recursion in redact_structure + non-string passthrough
        nested = ({"tok": "ghp_" + "A" * 24, "n": 7}, ["~/secret/file"])
        cleaned = security.redact_structure(nested, redact_paths=True)
        self.assertIsInstance(cleaned, tuple)
        self.assertEqual(cleaned[0]["tok"], "<redacted>")
        self.assertEqual(cleaned[0]["n"], 7)
        self.assertEqual(cleaned[1][0], "<path>")

        # has_symlink_component relative path traversal and broken symlink check
        base = self.tmp / "ws"
        base.mkdir()
        (base / "real").mkdir()
        (base / "sublink").symlink_to(self.tmp)
        (base / "broken").symlink_to(self.tmp / "nonexistent_m6_target")
        self.assertTrue(security.has_symlink_component("sublink/foo", root=base))
        self.assertTrue(security.has_symlink_component("broken", root=base))
        self.assertFalse(security.has_symlink_component("./real/item.txt", root=base))

    def test_ledger_team_memory_scoping_and_agent_overrides(self):
        p1 = self.tmp / "proj1"
        p2 = self.tmp / "proj2"
        p1.mkdir()
        p2.mkdir()
        # Blank/secret-only lesson or duplicate lesson is skipped
        ledger.record_team_lesson("   ", category="backend", project=str(p1))
        ledger.record_team_lesson("Keep WAL mode enabled at ~/db/main.sqlite", category="backend", project=str(p1))
        ledger.record_team_lesson("Keep WAL mode enabled at ~/db/main.sqlite", category="backend", project=str(p1))
        ledger.record_team_lesson("Other project lesson", category="tests", project=str(p2))

        mem_p1 = ledger.read_team_memory(project=str(p1))
        self.assertEqual(len(mem_p1), 1)
        self.assertNotIn("~/db/main.sqlite", mem_p1[0]["lesson"])

        # Global memory_scope shows both projects' lessons
        with mock.patch("omnicli.settings.get", return_value="global"):
            mem_all = ledger.read_team_memory(project=str(p1))
        self.assertEqual(len(mem_all), 2)

        # Agent quota parser + override validation + load_agent_specs + agy model-embedded effort
        self.assertIsNotNone(agents.parse_quota_reset("usage resets at 3pm"))
        self.assertIsNotNone(agents.parse_quota_reset("limit resets 14:30"))
        self.assertIsNotNone(agents.parse_quota_reset("try again in 1h 30m"))
        self.assertIsNone(agents.parse_quota_reset("resets 25:00am"))
        self.assertIsNone(agents.parse_quota_reset("unrelated stderr"))
        cleaned_ov, warn_ov = security.validate_agent_override("bad", {"readonly": ["echo", "--yolo", "{prompt}"]})
        self.assertIsNone(cleaned_ov)
        self.assertTrue(any("forbidden permission-bypass flag" in w for w in warn_ov))

        agy_spec = dict(agents.BUILTIN_AGENTS["agy"], id="agy")
        self.assertEqual(agents.effort_levels(agy_spec, "gemini-3.8-flash-high"), ["high"])

        cfg_p = paths.agents_config_path()
        cfg_p.parent.mkdir(parents=True, exist_ok=True)
        cfg_p.write_text('{"agents": {" ": {"name": "blank"}, "muse": {"name": "Custom Muse"}}, "disabled": ["claude"]}', encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()):
            loaded = agents.load_agent_specs(cfg_p)
        self.assertNotIn("claude", loaded)
        self.assertEqual(loaded["muse"]["name"], "Custom Muse")

        cfg_p.write_text("{bad json", encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertIn("claude", agents.load_agent_specs(cfg_p))

        # Ledger edge branches: bool/string finite checks + run_dir filter
        self.assertEqual(ledger._finite_float(True, default=1.5), 1.5)
        self.assertEqual(ledger._finite_int("12.0", default=0), 12)
        self.assertEqual(ledger._finite_int("NaN", default=7), 7)
        ledger.record({"agent": "z1", "run_dir": "/p/one", "ok": True})
        ledger.record({"agent": "z1", "run_dir": "/p/two", "ok": False})
        self.assertEqual(len(ledger.read(run_dir="/p/one")), 1)

        # Security resolve_within(allow_root=True), verify_owner_and_perms, safe_read_text, ensure_private_dir
        with self.assertRaises(security.SecurityError):
            security.ensure_private_dir("/tmp/bad\x00dir")
        root_dir = self.tmp / "rdir"
        root_dir.mkdir()
        self.assertEqual(security.resolve_within(root_dir, ".", allow_root=True), root_dir.resolve())

        perm_file = root_dir / "wide.json"
        perm_file.write_text("{}", encoding="utf-8")
        perm_file.chmod(0o644)
        with self.assertRaises(security.SecurityError):
            security.verify_owner_and_perms(perm_file, fix_perms=False, allow_missing=False)
        security.verify_owner_and_perms(perm_file, fix_perms=True, allow_missing=False)
        self.assertEqual(os.stat(perm_file).st_mode & 0o077, 0)

        with self.assertRaises(security.SecurityError):
            security.safe_read_text(root_dir, allow_missing=False)
        with self.assertRaises(FileNotFoundError):
            security.safe_read_text(root_dir / "missing.txt", allow_missing=False)
        with self.assertRaises(security.SecurityError):
            security.atomic_write_text(self.tmp / "outside.txt", "nope", root=root_dir)


if __name__ == "__main__":
    unittest.main()
