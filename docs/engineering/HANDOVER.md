# Engineering Handover Ledger

This file records verified checkpoints, environment caveats, open risks, and next executable actions so any fresh Gemini 4 Hydrogen session can resume seamlessly without redoing completed work.

---

## Latest Checkpoint: M0 — Investigation & Baseline (In Progress -> Committing Now)

- **Branch:** `engineering/production-grade-transformation` (cleanly branched from `main` at `59615e84d469081b4f9417bef56b357bb197553a`)
- **Working Copy Notes:** `.omnicli/` is gitignored; untracked `.omnicli/HANDOFF.md` (dated `2026-11-15`) remains untouched locally and ignored by git.

### Environment & Tooling Caveats Discovered (macOS arm64 Host)
1. Standard agent terminal sandbox blocks `/var/db/xcode_select_link` (breaking `/usr/bin/git` and `/usr/bin/python3` shims), TCP port binding (`office`/`chat` tests), nested `sandbox-exec` (`sandbox_apply: Operation not permitted`), and outbound network access.
2. Inside the standard sandbox, always prepend `PATH="/Library/Developer/CommandLineTools/usr/bin:$PATH" DEVELOPER_DIR=/Library/Developer/CommandLineTools` and use `/Library/Developer/CommandLineTools/usr/bin/python3` (`Python 3.9.6`) and `/Library/Developer/CommandLineTools/usr/bin/git` (`Git 2.50.1`).
3. Reserve unsandboxed execution (`BypassSandbox: true`) strictly for full host `unittest` runs (verifying real `sandbox-exec` + TCP socket tests) and `git push` / `git fetch`.

### Baseline Verification Snapshot
- Unsandboxed host test run: `PYTHONPATH=. /usr/bin/python3 -m unittest discover -s tests -p "test_*.py"` -> **542 tests passed (`58.237s`)**.
- Nested-sandbox run: **542 tests (`25` nested `sandbox-exec` failures, `2` TCP bind errors, `2` skips)** — expected outer-sandbox constraints. Notice `test_team_flags.py` & `test_arena_e2e.py` already set `verify_sandbox="false"` when testing inside restricted runners; production defaults MUST stay fail-closed (`verify_sandbox=True`).
- Packaging baseline check: `pip wheel --no-deps --no-build-isolation` under Python 3.9's `setuptools 58.0.4` emitted `UNKNOWN-0.0.0-py3-none-any.whl` (`pyproject.toml` `[project]` requires `setuptools >= 61.0` — addressed in M8).
- Python 3.9 runtime compatibility bug caught in `omnicli/cli.py:153` (`import tomllib`, Python 3.11+ only — fix in M2/M1 compatibility pass).

### Next Immediate Actions (M1 Execution Sequence)
1. Push initial M0 checkpoint commit (`docs/engineering/*`) to `origin/engineering/production-grade-transformation`.
2. Inspect exact lines of existing security tests (`tests/test_safecmd.py`, `tests/test_cmd_office.py`, `tests/test_budgets.py`, `tests/test_foundation.py`, `tests/test_team_flags.py`) so M1 fixes strengthen invariants without breaking documented CLI/test contracts inadvertently.
3. Implement M1 step by step:
   - `omnicli/security.py` + `SECURITY.md`
   - `omnicli/safecmd.py` fail-closed sandbox + strict parser/flag/symlink hardening & `omnicli/conductor.py` `verify_passed` fix
   - `omnicli/engine.py`, `omnicli/context.py`, `omnicli/planner.py`, `omnicli/recipes.py` shell-free / single-pass / safe path execution
   - `omnicli/agents.py`, `omnicli/conductor.py`, `omnicli/budgets.py`, `omnicli/runs.py`, `omnicli/paths.py`, `omnicli/ledger.py`, `omnicli/commands/{usage,visual,doctor,arena,undo,pr,sessions,review,chat}.py` env filtering, safe git, `0o700`/`0o600` permissions, state validation, symlink checks
   - `omnicli/commands/office.py`, `omnicli/commands/office_assets/base.js`, `omnicli/commands/export.py`, `omnicli/commands/logs.py`, `omnicli/commands/status.py` auth/origin/CSP/redaction/terminal hygiene
   - Add dedicated adversarial security regression tests (`tests/test_security.py` + additions to `tests/test_safecmd.py` / `tests/test_cmd_office.py`)
4. Run full unsandboxed host test suite, invoke `red_team_specialist` + `independent_reviewer` subagents, update `docs/engineering/*`, commit & push M1.
