"""Tests for CI workflow hardening, static compatibility audits, packaging gates, and Python 3.9 TOML parsing."""

from __future__ import annotations

import atexit
import io
import json
import os
from pathlib import Path
import shutil
import sys
import tarfile
import tempfile
import unittest
from unittest import mock
import zipfile

if "OMNICLI_HOME" not in os.environ:
    _CI_TEST_HOME = tempfile.mkdtemp(prefix="omnicli-ci-env-")
    os.environ["OMNICLI_HOME"] = _CI_TEST_HOME
    atexit.register(shutil.rmtree, _CI_TEST_HOME, True)

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from omnicli import __version__, cli
from scripts import ci_checks
from scripts.measure_coverage import CRITICAL_MODULES


class TestRepositoryCiChecks(unittest.TestCase):
    def test_repo_passes_all_static_and_workflow_checks(self):
        self.assertEqual(ci_checks.check_python_sources(REPO_ROOT), [])
        self.assertEqual(ci_checks.check_pyproject_and_deps(REPO_ROOT), [])
        self.assertEqual(ci_checks.check_forbidden_flags_and_secrets(REPO_ROOT), [])
        self.assertEqual(ci_checks.check_workflows(REPO_ROOT), [])

    def test_workflows_cover_expected_jobs_os_python_matrix_and_pins(self):
        wf_dir = REPO_ROOT / ".github" / "workflows"
        files = sorted(wf_dir.glob("*.yml"))
        self.assertGreaterEqual(len(files), 2)
        ci_text = (wf_dir / "ci.yml").read_text(encoding="utf-8")
        for needle in (
            "static-hygiene:",
            "test-matrix:",
            "packaging:",
            "benchmark-smoke:",
            "ubuntu-latest",
            "ubuntu-24.04",
            "macos-latest",
            '"3.9"',
            '"3.10"',
            '"3.11"',
            '"3.12"',
            '"3.13"',
            "bubblewrap",
            "persist-credentials: false",
            "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1",
            "actions/setup-python@6d4fd22b20465ccc0f7354476588e8df7c9ca0e0",
            "actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9",
        ):
            self.assertIn(needle, ci_text)
        sec_text = (wf_dir / "security.yml").read_text(encoding="utf-8")
        for needle in (
            "schedule:",
            "security-and-evals:",
            "ubuntu-latest",
            "ubuntu-24.04",
            "macos-latest",
            "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1",
            "actions/setup-python@6d4fd22b20465ccc0f7354476588e8df7c9ca0e0",
            "tests.test_safecmd",
            "tests.test_m10_release_assurance",
            "eval --simulate-routing --no-save --json",
        ):
            self.assertIn(needle, sec_text)

    def test_py39_toml_fallback_parses_pyproject_multiline_and_quoted_keys(self):
        raw = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
        with mock.patch.dict(sys.modules, {"tomllib": None, "tomli": None}):
            data = cli._load_toml(raw)
        self.assertEqual(data["project"]["name"], "omnicli")
        self.assertEqual(data["project"]["version"], __version__)
        self.assertIn("Programming Language :: Python :: 3", data["project"]["classifiers"])
        self.assertEqual(data["project"]["scripts"]["omnicli"], "omnicli.cli:main")
        self.assertEqual(data["project"]["scripts"]["cliconnect"], "omnicli.cli:main")
        self.assertEqual(data["tool"]["setuptools"]["package-data"]["omnicli.commands"], ["office_assets/*"])

    def test_py39_toml_fallback_handles_complex_quoted_keys_inline_tables_and_aot(self):
        sample = '''
"".sub = 2
" a " = "ws"
"a=b" = "eq-val"
"x\\"y".z = "esc"
empty_arr = []
multiline = [
    "one", # item comment
    "two",
]
inline = {a.b = 1, "c=d" = [2, 3], "'q'" = 4}

[""]
k = true

[[items]]
name = "first"

[[items]]
name = "second"
'''
        with mock.patch.dict(sys.modules, {"tomllib": None, "tomli": None}):
            parsed = cli._load_toml(sample)
        self.assertEqual(parsed[""]["sub"], 2)
        self.assertEqual(parsed[""]["k"], True)
        self.assertEqual(parsed[" a "], "ws")
        self.assertEqual(parsed["a=b"], "eq-val")
        self.assertEqual(parsed['x"y']["z"], "esc")
        self.assertEqual(parsed["empty_arr"], [])
        self.assertEqual(parsed["multiline"], ["one", "two"])
        self.assertEqual(parsed["inline"], {"a": {"b": 1}, "c=d": [2, 3], "'q'": 4})
        self.assertEqual(parsed["items"], [{"name": "first"}, {"name": "second"}])

        sample_root_empty = '"" = "root"\n'
        with mock.patch.dict(sys.modules, {"tomllib": None, "tomli": None}):
            self.assertEqual(cli._load_toml(sample_root_empty), {"": "root"})


class TestCiCheckNegativeGates(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="omnicli-ci-test-")).resolve()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_workflow_audit_rejects_security_regressions(self):
        wf_dir = self.tmp / ".github" / "workflows"
        wf_dir.mkdir(parents=True)
        bad_wf = wf_dir / "bad.yml"
        bad_wf.write_text(
            """name: Bad
on:
  pull_request_target:
permissions: write-all
jobs:
  build:
    runs-on: ubuntu-latest
    permissions:
      contents: write
    steps:
      - name: Checkout
        uses: actions/checkout@v4
      - name: Injected run
        run: echo "${{ github.event.pull_request.title }}"
      - name: Multiline injected
        run: |
          echo ok
          # ${{ github.head_ref }}
""",
            encoding="utf-8",
        )
        errs = ci_checks.check_workflows(self.tmp)
        joined = "\n".join(errs)
        for token in (
            "pull_request_target",
            "top-level permissions",
            "overly broad permission",
            "full 40-char commit SHA",
            "inline run",
            "run block",
            "concurrency",
            "timeout-minutes",
            "contents: read",
        ):
            self.assertIn(token, joined)

    def test_workflow_audit_rejects_checkout_without_persist_credentials_false(self):
        wf = self.tmp / "checkout.yml"
        wf.write_text(
            """name: MissingPersist
on:
  push:
permissions: {}
concurrency:
  group: ci
  cancel-in-progress: true
jobs:
  test:
    runs-on: ubuntu-latest
    timeout-minutes: 5
    permissions:
      contents: read
    steps:
      - name: Checkout
        uses: actions/checkout@11d5960a326750d5838078e36cf38b85af677262
      - run: echo ok
""",
            encoding="utf-8",
        )
        errs = ci_checks.check_workflow_file(wf, self.tmp)
        self.assertTrue(any("persist-credentials: false" in e for e in errs), errs)

    def test_workflow_audit_catches_comment_and_spacing_bypasses(self):
        wf = self.tmp / "bypasses.yml"
        wf.write_text(
            """name: BypassTests
on: [push, pull_request_target] # inline comment
permissions: {} # top comment
concurrency:
  group: ci
  cancel-in-progress: true
jobs:
  sneaky: # comment on job
    runs-on: ubuntu-latest
    timeout-minutes: 5
    permissions: # comment on perms
      contents: read
      packages:  write
      id-token:write
    steps:
      - name: Commented block scalar
        run: | # inline setup comment
          echo "${{ github.event.issue.title }}"
      - name: Indented block scalar
        run: |2
          echo "${{ github.head_ref }}"
""",
            encoding="utf-8",
        )
        errs = ci_checks.check_workflow_file(wf, self.tmp)
        joined = "\n".join(errs)
        self.assertIn("pull_request_target", joined)
        self.assertIn("packages:  write", joined)
        self.assertIn("id-token:write", joined)
        self.assertEqual(sum(1 for e in errs if "run block" in e), 2, errs)

    def test_python_source_audit_rejects_py310_features_non_stdlib_and_shell_true(self):
        pkg = self.tmp / "omnicli"
        pkg.mkdir()
        (pkg / "bad_py310.py").write_text(
            """import requests
import tomllib
from datetime import datetime
from typing import Self

def foo(x: int | str) -> None:
    if isinstance(x, int | str):
        pass
    _ = datetime.UTC
    list(zip([1], [2], strict=True))

import subprocess
subprocess.run("echo hi", shell=True)
""",
            encoding="utf-8",
        )
        errs = ci_checks.check_python_sources(self.tmp)
        joined = "\n".join(errs)
        for expected in (
            "requests",
            "tomllib",
            "Self",
            "PEP 604",
            "isinstance(..., A | B)",
            "datetime.UTC",
            "zip(..., strict=...)",
            "shell=True",
        ):
            self.assertIn(expected, joined)

        (pkg / "bad_utc_import.py").write_text("from datetime import UTC\n", encoding="utf-8")
        self.assertTrue(any("datetime.UTC" in e for e in ci_checks.check_python_sources(self.tmp)))

    def test_coverage_and_bench_gates_reject_invalid_reports(self):
        cov = self.tmp / "cov.json"
        modules = [{"module": m, "exec_lines": 100, "pct": 92.0} for m in CRITICAL_MODULES]
        cov.write_text(
            json.dumps({
                "tests_ok": True,
                "tests_run": 10,
                "failures": 0,
                "errors": 0,
                "critical_pct": 92.0,
                "modules": modules,
            }),
            encoding="utf-8",
        )
        self.assertEqual(ci_checks.check_coverage_file(cov, 85.0), [])
        self.assertTrue(any("< threshold" in e for e in ci_checks.check_coverage_file(cov, 95.0)))

        modules_zero = list(modules)
        modules_zero[0] = {"module": CRITICAL_MODULES[0], "exec_lines": 10, "pct": 0.0}
        cov.write_text(
            json.dumps({
                "tests_ok": False,
                "tests_run": 0,
                "failures": 1,
                "errors": 0,
                "critical_pct": 88.0,
                "modules": modules_zero,
            }),
            encoding="utf-8",
        )
        errs = ci_checks.check_coverage_file(cov, 85.0)
        self.assertGreaterEqual(len(errs), 3)

        bench = self.tmp / "bench.json"
        valid_rt = {k: 1.5 for k in ci_checks.BENCH_RUNTIME_KEYS}
        bench.write_text(
            json.dumps({
                "cli_cold_start": {"runs": 3, "median_ms": 20.0, "min_ms": 18.0, "max_ms": 24.0},
                "runtime": valid_rt,
            }),
            encoding="utf-8",
        )
        self.assertEqual(ci_checks.check_bench_file(bench, 3), [])
        self.assertTrue(any("expected 5" in e for e in ci_checks.check_bench_file(bench, 5)))
        valid_rt["redact_plain_1mb_ms"] = True
        bench.write_text(
            json.dumps({
                "cli_cold_start": {"runs": 3, "median_ms": 20.0, "min_ms": 18.0, "max_ms": 24.0},
                "runtime": valid_rt,
            }),
            encoding="utf-8",
        )
        self.assertTrue(any("invalid: True" in e for e in ci_checks.check_bench_file(bench, 3)))

    def test_dist_gate_validates_wheel_and_sdist_and_catches_leaks(self):
        dist = self.tmp / "dist"
        dist.mkdir()
        site = self.tmp / "site"
        for asset in ci_checks.OFFICE_ASSETS:
            p = site / asset
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("asset", encoding="utf-8")

        whl = dist / f"omnicli-{__version__}-py3-none-any.whl"
        with zipfile.ZipFile(whl, "w") as zf:
            for asset in ci_checks.OFFICE_ASSETS:
                zf.writestr(asset, "ok")
            zf.writestr(f"omnicli-{__version__}.dist-info/METADATA", f"Metadata-Version: 2.1\nName: omnicli\nVersion: {__version__}\n")
            zf.writestr(f"omnicli-{__version__}.dist-info/entry_points.txt", "[console_scripts]\nomnicli = omnicli.cli:main\ncliconnect = omnicli.cli:main\n")

        sdist = dist / f"omnicli-{__version__}.tar.gz"
        with tarfile.open(sdist, "w:gz") as tf:
            for rel in ("pyproject.toml", "README.md", "omnicli/__init__.py", *ci_checks.OFFICE_ASSETS):
                raw = b"data"
                ti = tarfile.TarInfo(f"omnicli-{__version__}/{rel}")
                ti.size = len(raw)
                tf.addfile(ti, io.BytesIO(raw))

        self.assertEqual(ci_checks.check_dist_dir(dist, site), [])

        # Inject tests/ leak into wheel -> must fail
        with zipfile.ZipFile(whl, "a") as zf:
            zf.writestr("tests/test_leak.py", "pass")
        errs = ci_checks.check_dist_dir(dist, site)
        self.assertTrue(any("forbidden files" in e for e in errs), errs)


if __name__ == "__main__":
    unittest.main()
