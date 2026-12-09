# Engineering Handover Ledger

This file records verified checkpoints, environment caveats, open risks, and next executable actions so any fresh Gemini 4 Hydrogen session can resume seamlessly without redoing completed work.

---

## Latest Checkpoint: M3 — Clean Modular Architecture (DONE -> Committing & Pushing; Starting M4)

- **Branch:** `engineering/production-grade-transformation` (M0 `91a9089`, M1 `80b6aec`, M2 `2964c0a` on remote; M3 committing now)
- **Working Copy Notes:** `.omnicli/` is gitignored; untracked `.omnicli/HANDOFF.md` remains untouched locally and ignored by git.

### Environment & Tooling Caveats Discovered (macOS arm64 Host)
1. Standard agent terminal sandbox blocks `/var/db/xcode_select_link` (breaking `/usr/bin/git` and `/usr/bin/python3` shims), TCP port binding (`office`/`chat` tests), nested `sandbox-exec` (`sandbox_apply: Operation not permitted`), and outbound network access. Also `os.waitid` is absent in macOS Python 3.9 (`runtime_proc.py` handles `_HAS_WAITID` cleanly across macOS and Linux).
2. Inside the standard sandbox, always prepend `PATH="/Library/Developer/CommandLineTools/usr/bin:$PATH" DEVELOPER_DIR=/Library/Developer/CommandLineTools` and use `/Library/Developer/CommandLineTools/usr/bin/python3` (`Python 3.9.6`) and `/Library/Developer/CommandLineTools/usr/bin/git` (`Git 2.50.1`).
3. Reserve unsandboxed execution (`BypassSandbox: true`) strictly for full host `unittest` runs (verifying real `sandbox-exec` + TCP socket tests) and `git push` / `git fetch`.

### Verified Snapshot (Post-M3)
- Unsandboxed host test run: `PYTHONPATH=. /Library/Developer/CommandLineTools/usr/bin/python3 -m unittest discover -s tests -p "test_*.py"` -> **592 tests passed (`59.918s`, OK)** (`542` baseline + `27` M1 + `17` M2 + `6` M3 tests).
- Syntax & AST checks: `compileall -q omnicli tests` -> exit `0`; zero Python 3.10+ AST constructs across `omnicli/`.
- Review gates: `python_architect` -> **PASS**; `independent_reviewer` -> static **PASS** (non-blocking findings applied + re-verified via 592-test host run).
- Remaining queued work: M4 evidence-based routing/evals -> M5 profiling -> M6 test/coverage expansion -> M7 CI/CD -> M8 packaging (`UNKNOWN-0.0.0` `setuptools 58.0.4` metadata fix) & docs/UX -> M9 final audit.

### Next Immediate Actions (M4 Execution Sequence)
1. Inspect `ledger.py` (`skill_rankings`, `skill_recommendations`), `conductor.py` (`_pick_worker`), `commands/arena.py`, and `commands/tune.py`.
2. Upgrade multi-agent task routing to score candidates using weighted task category evidence (`first_try_rate`, revision burden, recent reliability, latency, current worker load, and active quota state) without hard-coded model hierarchies.
3. Build a reproducible offline evaluation harness (`tests/fake_agent.py` + deterministic fixtures) storing machine-readable evaluation artifacts and add regression tests verifying routing improvements and arena/tune integrity.
