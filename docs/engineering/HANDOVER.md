# Engineering Handover Ledger

This file records verified checkpoints, environment caveats, open risks, and next executable actions so any fresh Gemini 4 Hydrogen session can resume seamlessly without redoing completed work.

---

## Latest Checkpoint: M4 — Intelligent Routing & Eval Harness (DONE -> Committing & Pushing; Starting M5)

- **Branch:** `engineering/production-grade-transformation` (M0 `91a9089`, M1 `80b6aec`, M2 `2964c0a`, M3 `0a6befb` on remote; M4 committing now)
- **Working Copy Notes:** `.omnicli/` is gitignored; untracked `.omnicli/HANDOFF.md` remains untouched locally and ignored by git.

### Environment & Tooling Caveats Discovered (macOS arm64 Host)
1. Standard agent terminal sandbox blocks `/var/db/xcode_select_link` (breaking `/usr/bin/git` and `/usr/bin/python3` shims), TCP port binding (`office`/`chat` tests), nested `sandbox-exec` (`sandbox_apply: Operation not permitted`), and outbound network access. Also `os.waitid` is absent in macOS Python 3.9 (`runtime_proc.py` handles `_HAS_WAITID` cleanly across macOS and Linux).
2. Inside the standard sandbox, always prepend `PATH="/Library/Developer/CommandLineTools/usr/bin:$PATH" DEVELOPER_DIR=/Library/Developer/CommandLineTools` and use `/Library/Developer/CommandLineTools/usr/bin/python3` (`Python 3.9.6`) and `/Library/Developer/CommandLineTools/usr/bin/git` (`Git 2.50.1`).
3. Reserve unsandboxed execution (`BypassSandbox: true`) strictly for full host `unittest` runs (verifying real `sandbox-exec` + TCP socket tests) and `git push` / `git fetch`.

### Verified Snapshot (Post-M4)
- Unsandboxed host test run: `PYTHONPATH=. /Library/Developer/CommandLineTools/usr/bin/python3 -m unittest discover -s tests -p "test_*.py"` -> **608 tests passed (`48.965s`, OK)** (`542` baseline + `27` M1 + `17` M2 + `6` M3 + `16` M4 tests).
- Syntax & AST checks: `compileall -q omnicli tests` -> exit `0`; zero Python 3.10+ AST constructs across `omnicli/`.
- Review gates: `independent_reviewer` -> static **PASS** (`bf2d3c4a`) + full 608-test host execution passed.
- Remaining queued work: M5 profiling & optimization -> M6 test/coverage expansion -> M7 CI/CD -> M8 packaging (`UNKNOWN-0.0.0` `setuptools 58.0.4` metadata fix) & docs/UX -> M9 final audit.

### Next Immediate Actions (M5 Execution Sequence)
1. Profile CLI startup (`-X importtime`), scanner/runs/ledger loading, DAG scheduling, `security.redact_secrets` regex throughput, and `status`/`logs` rendering under synthetic large datasets (`time.perf_counter()` / `cProfile`).
2. Optimize confirmed bottlenecks without compromising Python 3.9 compatibility or security/reliability guarantees.
3. Record reproducible before/after benchmarks in `docs/engineering/BENCHMARK_RESULTS.md`, run full regression suite, commit & push M5.
