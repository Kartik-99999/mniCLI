# Engineering Handover Ledger

This file records verified checkpoints, environment caveats, open risks, and next executable actions so any fresh Gemini 4 Hydrogen session can resume seamlessly without redoing completed work.

---

## Latest Checkpoint: M10 — Final Release Assurance & Independent Verification (IN PROGRESS -> Pre-Push Ready)

- **Branch:** `engineering/production-grade-transformation` (M0–M9 through `7d9eff0`, M10 intermediate CI fix `1bd13e4`)
- **Working Copy Notes:** `.omnicli/` is gitignored; untracked `.omnicli/HANDOFF.md` remains untouched locally. No public PyPI uploads, Git tags, or merges into `main` were performed (requires explicit user authorization).

### Environment & Tooling Caveats Discovered (macOS arm64 Host)
1. Standard agent terminal sandbox blocks `/var/db/xcode_select_link` (breaking `/usr/bin/git` and `/usr/bin/python3` shims), TCP port binding (`office`/`chat`/`security` tests), nested `sandbox-exec` (`sandbox_apply: Operation not permitted`), and outbound network access. Also `os.waitid` lacks `WNOWAIT` in macOS Python 3.9 (`runtime_proc.py` handles `_HAS_WAITID` across macOS and Linux cleanly).
2. Inside the standard sandbox, always prepend `PATH="/Library/Developer/CommandLineTools/usr/bin:$PATH" DEVELOPER_DIR=/Library/Developer/CommandLineTools` and use `/Library/Developer/CommandLineTools/usr/bin/python3` (`Python 3.9.6`) and `/Library/Developer/CommandLineTools/usr/bin/git` (`Git 2.50.1`).
3. Reserve unsandboxed execution (`BypassSandbox: true`) strictly for full host `unittest` / coverage runs (verifying real `sandbox-exec` + TCP socket tests) and `git push` / `git fetch`.

### Verified Snapshot (M10 Pre-Push / Post-Hardening Baseline)
- **Standalone Host Test Suite:** `Ran 665 tests` -> **`OK`** (`0` failures, `0` errors, `1` Linux-only `bwrap` skip on macOS `tests/test_security.py:173-174`).
- **Traced Coverage Run:** `scripts/measure_coverage.py --json` -> **`665` tests (`ok=True`, `F=0`, `E=0`, `S=1`)**, **Critical Modules (`18`): `90.2%`** (`6,332/7,021`), **Overall: `85.8%`** (`14,773/17,213`), `--check-coverage --min-critical 85.0` -> **`[PASS]`**.
- **Static Hygiene, Benchmark & Packaging:** `scripts/ci_checks.py` -> **`[PASS]`**; `scripts/benchmark.py --runs 3 --json` -> `--check-bench` **`[PASS]`** (`24.73 ms` median cold start); legacy `setuptools` `--no-build-isolation` `omnicli-2.0.0` wheel + `sdist` + isolated venv `--check-dist` -> **`[PASS]`** (`omnicli v2.0.0`, `eval --simulate-routing --no-save --json`: `5/5`).
- **M10 Specialist Reviews:** `devops_release_engineer` (`0373284f`), `security_engineer` (`e15c00ad`), `red_team_specialist` (`e9a4efa3`), `systems_concurrency_engineer` (`c100230e`), `qa_engineer` (`e914bed3`), plus `independent_reviewer` (`6ba136d9` — all High/Medium/Low findings addressed for re-verification).
- **Disclosed Limitations & Next Operator Actions:**
  1. Monitor live GitHub Actions workflow execution on `engineering/production-grade-transformation` (`ci.yml` & `security.yml` across `ubuntu-24.04` Py `3.9`, `ubuntu-latest` Py `3.10–3.13` with live `bwrap`, and `macos-latest` Py `3.9–3.13`).
  2. When ready to publish or merge, review Draft PR against `main`, create annotated tag/release, and publish to PyPI only with explicit maintainer approval (`pypi.org` verified `404` / available).
  3. Disclosed minor notes: native Windows is unsupported without WSL2 (`docs/COMPATIBILITY.md`), verification sandboxing is defense-in-depth rather than VM/hypervisor isolation (`SECURITY.md`), and two explicitly allowlisted operator `shell=True` features exist in `chat.py` (`!cmd`) and `visual.py` (`--start-command`).
