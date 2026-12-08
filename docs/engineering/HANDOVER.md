# Engineering Handover Ledger

This file records verified checkpoints, environment caveats, open risks, and next executable actions so any fresh Gemini 4 Hydrogen session can resume seamlessly without redoing completed work.

---

## Latest Checkpoint: M1 — Critical Security Hardening (DONE -> Committing & Pushing; Starting M2)

- **Branch:** `engineering/production-grade-transformation` (M0 commit `91a9089` on remote; M1 checkpoint committing now)
- **Working Copy Notes:** `.omnicli/` is gitignored; untracked `.omnicli/HANDOFF.md` remains untouched locally and ignored by git.

### Environment & Tooling Caveats Discovered (macOS arm64 Host)
1. Standard agent terminal sandbox blocks `/var/db/xcode_select_link` (breaking `/usr/bin/git` and `/usr/bin/python3` shims), TCP port binding (`office`/`chat` tests), nested `sandbox-exec` (`sandbox_apply: Operation not permitted`), and outbound network access.
2. Inside the standard sandbox, always prepend `PATH="/Library/Developer/CommandLineTools/usr/bin:$PATH" DEVELOPER_DIR=/Library/Developer/CommandLineTools` and use `/Library/Developer/CommandLineTools/usr/bin/python3` (`Python 3.9.6`) and `/Library/Developer/CommandLineTools/usr/bin/git` (`Git 2.50.1`).
3. Reserve unsandboxed execution (`BypassSandbox: true`) strictly for full host `unittest` runs (verifying real `sandbox-exec` + TCP socket tests) and `git push` / `git fetch`.

### Verified Snapshot (Post-M1)
- Unsandboxed host test run: `PYTHONPATH=. /Library/Developer/CommandLineTools/usr/bin/python3 -m unittest discover -s tests -p "test_*.py"` -> **569 tests passed (`59.114s`, OK)** (`542` baseline + `27` M1 adversarial tests in `tests/test_security.py`).
- Syntax check: `compileall -q omnicli tests` -> exit `0`.
- Review gates: `independent_reviewer` -> **PASS**; `red_team_specialist` -> **PASS**.
- Remaining pre-M2 defects: Packaging baseline (`UNKNOWN-0.0.0` with `setuptools 58.0.4`, queued for M8) and Python 3.9 `import tomllib` bug in `omnicli/cli.py:153` + `REL-01..REL-06` (next up in M2).

### Next Immediate Actions (M2 Execution Sequence)
1. Build `omnicli/runtime_proc.py` (`selectors.DefaultSelector` non-blocking stdout/stderr streaming, monotonic deadlines, `CancelToken` self-pipe wakeup, race-free PGID `start_new_session=True` two-phase reaper, `pipefail` + `SIGPIPE` pipeline handling, timeout negation fix for `REL-01` & `REL-04`).
2. Build `omnicli/dag.py` + harden `context.py` & `engine.py` (strict Kahn cycle/missing-dep/duplicate-ID validation in both parallel & sequential modes, deterministic `{prev}`, transitive skip, run-ID-scoped `OMNICLI_HOME/runs/<run_id>/<step.id>.stdout`, fix double fallback & `_print_lock` -> `REL-02`, `REL-03`, `REL-05`).
3. Build `omnicli/storage.py` + add schema validation & `.corrupt-<ts>` quarantine in `settings.py`, `runs.py`, `ledger.py`, `profiles.py`, `budgets.py`, `conductor.py` (`REL-05`, `REL-06`), fix `Conductor` locks & `_git()` timeout, plus fix Python 3.9 `tomllib` in `cli.py:153`.
4. Add concurrency/deadlock/timeout/DAG/corruption tests (`tests/test_runtime.py`), run full host suite, review with `systems_concurrency_engineer` + `independent_reviewer`, commit & push M2, then advance through **M3–M9**.
