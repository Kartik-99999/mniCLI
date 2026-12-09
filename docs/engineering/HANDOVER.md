# Engineering Handover Ledger

This file records verified checkpoints, environment caveats, open risks, and next executable actions so any fresh Gemini 4 Hydrogen session can resume seamlessly without redoing completed work.

---

## Latest Checkpoint: M9 — Independent Final Engineering Audit & Sign-Off (COMPLETED -> Pushed to `engineering/production-grade-transformation`)

- **Branch:** `engineering/production-grade-transformation` (M0 `91a9089`, M1 `80b6aec`, M2 `2964c0a`, M3 `0a6befb`, M4 `20de82c`, M5 `5f36b6e`, M6 `5d88a8a`, M7 `aa5111d`, M8 `c483c5c`, plus M9 final sign-off commit on top of `c483c5c`)
- **Working Copy Notes:** `.omnicli/` is gitignored; untracked `.omnicli/HANDOFF.md` remains untouched locally. No public PyPI uploads, Git tags, or merges into `main` were performed (requires explicit user authorization).

### Environment & Tooling Caveats Discovered (macOS arm64 Host)
1. Standard agent terminal sandbox blocks `/var/db/xcode_select_link` (breaking `/usr/bin/git` and `/usr/bin/python3` shims), TCP port binding (`office`/`chat`/`security` tests), nested `sandbox-exec` (`sandbox_apply: Operation not permitted`), and outbound network access. Also `os.waitid` lacks `WNOWAIT` in macOS Python 3.9 (`runtime_proc.py` handles `_HAS_WAITID` across macOS and Linux cleanly).
2. Inside the standard sandbox, always prepend `PATH="/Library/Developer/CommandLineTools/usr/bin:$PATH" DEVELOPER_DIR=/Library/Developer/CommandLineTools` and use `/Library/Developer/CommandLineTools/usr/bin/python3` (`Python 3.9.6`) and `/Library/Developer/CommandLineTools/usr/bin/git` (`Git 2.50.1`).
3. Reserve unsandboxed execution (`BypassSandbox: true`) strictly for full host `unittest` / coverage runs (verifying real `sandbox-exec` + TCP socket tests) and `git push` / `git fetch`.

### Verified Snapshot (Post-M9 Final Sign-Off)
- **Standalone Host Test Suite:** `Ran 656 tests in 66.878s` -> **`OK`** (`0` failures, `0` errors, `0` skipped).
- **Traced Coverage Run:** `scripts/measure_coverage.py --json` -> **`656` tests (`ok=True`, `F=0`, `E=0`, `S=0`)**, **Critical Modules (`18`): `90.5%`** (`6,085/6,725`), **Overall: `85.8%`** (`14,501/16,896`), `--check-coverage --min-critical 85.0` -> **`[PASS]`**.
- **Static Hygiene, Benchmark & Packaging:** `scripts/ci_checks.py` -> **`[PASS]`**; `scripts/benchmark.py --runs 3 --json` -> `--check-bench` **`[PASS]`** (`26.43 ms` median cold start on 3 runs; `25.22 ms` median on 8 runs); legacy `setuptools 58.0.4` `--no-build-isolation` `omnicli-2.0.0` wheel + `sdist` + isolated venv `--check-dist` -> **`[PASS]`** (`omnicli v2.0.0`, `eval --simulate-routing --no-save --json`: `5/5` evidence scenarios).
- **Review Gates:** `qa_engineer` (`9a16c08c` on `c483c5c`) **PASS**, `security_engineer` (`149c1769` on `c483c5c`) **PASS**, `independent_reviewer` (`d89cd656` on final M9 fixes) **PASS (`9.5 / 10`)**.
- **Disclosed Limitations & Next Operator Actions:**
  1. Monitor live GitHub Actions workflow execution on `engineering/production-grade-transformation` (`ubuntu-latest` AppArmor+`bwrap` + `macos-latest` across Python `3.9–3.13`).
  2. When ready to publish or merge, review PR diff against `main`, create annotated tag/release, and publish to PyPI only with explicit maintainer approval.
  3. Optional minor future housekeeping: unused `import tempfile` in `omnicli/commands/_doctor_checks.py:14`, minor `stdout` notices in non-exception usage paths (`usage.py:130`, `profiles.py:46`), native Windows non-support without WSL2, and intentionally allowlisted operator `shell=True` prompts in `chat.py`/`visual.py`.
