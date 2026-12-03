# Verification & Test Results Log

All test executions use isolated `OMNICLI_HOME` temporary directories and deterministic fakes/mocks (`tests/fake_agent.py` or temporary scripts). Live external AI provider CLIs are never invoked in automated verification.

---

## Baseline (M0 — Unmodified `main` at `59615e84d469081b4f9417bef56b357bb197553a`)

### 1. Full Test Suite (Unsandboxed Host Execution — Required for macOS `sandbox-exec` & Local HTTP Tests)

- **Command:** `PYTHONPATH=. /usr/bin/python3 -m unittest discover -s tests -p "test_*.py"`
- **Python Version:** Python 3.9.6 (`macOS`, `arm64`)
- **Result:** `Ran 542 tests in 58.237s` -> **`OK`** (`0` failures, `0` errors, `0` skipped)
- **Notes:** Verifies unmodified baseline before any edits.

### 2. Full Test Suite (Restricted Inner Seatbelt Terminal Sandbox)

- **Command:** `PATH="/Library/Developer/CommandLineTools/usr/bin:$PATH" DEVELOPER_DIR=/Library/Developer/CommandLineTools PYTHONPATH=. /Library/Developer/CommandLineTools/usr/bin/python3 -m unittest discover -s tests -p "test_*.py"`
- **Result:** `Ran 542 tests in 55.474s` -> **`FAILED (failures=25, errors=2, skipped=2)`**
- **Root Cause Analysis:**
  - `25 failures` + `2 skipped`: macOS outer terminal sandbox forbids nested `sandbox_apply` syscalls (`sandbox-exec: sandbox_apply: Operation not permitted`), causing `Conductor.run()` verification steps with `verify_sandbox=True` (default) and `test_safecmd` sandbox tests to fail/skip inside the nested sandbox.
  - `2 errors`: Outer terminal sandbox denies TCP socket bind (`office` and `chat` local HTTP server tests).
- **Important Implication:** Outer-sandbox-induced failures confirm real OS sandbox execution is invoked during host tests; production `verify_sandbox` must NEVER be weakened to pass nested-sandbox runs.

### 3. CLI & Packaging Smoke Checks (M0 Baseline)

- `bin/omnicli --no-banner --version` -> `omnicli v2.0.0` (exit 0)
- `bin/omnicli --no-banner doctor --json` -> exit 0; Python 3.9.6, package v2.0.0, git 2.50.1
- `python3 -m pip wheel --no-deps --no-build-isolation` with system `setuptools 58.0.4` -> produced `UNKNOWN-0.0.0-py3-none-any.whl` (**packaging defect confirmed**: PEP 621 `[project]` in `pyproject.toml` requires `setuptools >= 61.0` without fallback metadata or explicit `[build-system]` bounds / `setup.py` shim if building on Python 3.9's default setuptools).

### 4. Coverage Baseline

- Not yet measured in M0. Planned in M6 using stdlib `trace` (and `coverage` in CI if installed) targeting >=90% line/branch coverage across critical security, execution engine, and core orchestration modules.
