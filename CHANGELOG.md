# Changelog

All notable changes to **OmniCLI** (`https://github.com/Kartik-99999/mniCLI`) are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [2.0.0] - 2026-12-16 (Release Candidate / Engineering Transformation Branch)

### Security
- Centralized security controls in `omnicli/security.py` (`filtered_env()`, fail-closed symlink & workspace containment `resolve_within`, owner-only `0o700`/`0o600` atomic persistence `atomic_write_text`, file locking, HTTP security headers, and pattern-based secret redaction).
- Enforced fail-closed OS verification sandboxing (`verify_sandbox=true` default) using macOS `sandbox-exec` and Linux `bubblewrap` (`bwrap`), plus strict `safecmd.py` AST parsing and short/long/colon/bundled flag checks.
- Hardened host `git` invocations (`core.hooksPath=/dev/null`, `core.fsmonitor=false`, `credential.helper=`, `protocol.file.allow=never`, `protocol.ext.allow=never`) and symlink/traversal rejection on worktree merges, log collection, diffs, and exports.
- Hardened `omnicli office` localhost server with strict loopback `Host` / `Origin` / `Sec-Fetch-Site` validation, SHA-256 `script-src` CSP, `X-OmniCLI-Key` authentication, and URL fragment key scrubbing.
- Hardened command/adapter/env validation across `omnicli/security.py`, `safecmd.py`, `agents.py`, `context.py`, `engine.py`, `conductor*.py`, `conductor_git.py`, `commands/{doctor,arena,visual,review,status,logs,undo,chat,export}.py`, and `tests/test_m10_release_assurance.py` (getopt 3+ char prefix-abbreviation blocking, `sqlite3`/runner/JVM-prop/script-arg checks, macOS `.omnicli` & `.cargo/config.toml` SBPL read denial plus Linux `bwrap` `.cargo/config.toml` `/dev/null` masking, untrusted `.git/config` `filter.*`/`merge.*.driver`/`core.worktree` checks, monorepo `_repo_prefix` path scoping, isolated `agent_env()`, non-double-close `atomic_write_text`, and atomic `os.link`-based `storage.quarantine_corrupt_file`).

### Reliability & Execution Engine
- Built `omnicli/runtime_proc.py` providing non-blocking `selectors`-based stdout/stderr consumption, monotonic deadlines, PGID `start_new_session` process-tree reaping (Linux `waitid(WNOWAIT)` & macOS `killpg` compatibility), `CancelToken`, and `pipefail` + `SIGPIPE` verification pipeline semantics.
- Extracted `omnicli/dag.py` with upfront cycle, self-dependency, missing-dependency, and duplicate-ID rejection plus thread-safe `ExecutionContext` template rendering (`{prev}` disambiguation in parallel branches).
- Added `omnicli/storage.py` providing `fcntl.flock` concurrency serialization, atomic writes, typed config bounds/choices validation, and `.corrupt-<ts>` quarantine recovery.
- Fixed Python 3.9 TOML parsing (`_load_toml`, `_split_toml_kv`, `_split_toml_key`) for inline tables, quoted dotted keys, escapes, and multiline arrays without `tomllib`/`tomli`.

### Architecture & Multi-Agent Orchestration
- Incrementally decomposed monolithic orchestration and CLI command modules (`conductor.py` + `conductor_{tasks,execution,prompts,git}.py`; `commands/{chat,export,doctor,status,logs}` internal submodules) while preserving public facades and `omnicli/commands/` plugin APIs.
- Added evidence-based agent routing (`agent_reliability`, `score_candidates`, category-weighted `skill_rankings`) and quota-cap recovery in `omnicli/ledger.py` and `omnicli/conductor.py`.
- Added deterministic offline evaluation framework (`omnicli/evals.py` and `omnicli eval` command) with explicit `"simulated"` / `"fake"` / `"provider"` attribution.

### Performance
- Added PEP 562 lazy imports and lazy `CliScanner` initialization in `omnicli/cli.py`, exact substring hint prefilters + precompiled regexes in `omnicli/security.py`, single-pass reliability aggregation in `omnicli/ledger.py`, and `os.scandir` filtering in `omnicli/commands/_logs_parse.py`.
- Added reproducible offline benchmark suite (`scripts/benchmark.py`).

### Testing, CI/CD, Packaging & UX
- Added stdlib coverage measurement runner (`scripts/measure_coverage.py`) and static/security/workflow/dist gate (`scripts/ci_checks.py`).
- Expanded unit/integration/security/concurrency regression tests across `tests/test_*.py` (`665` total offline tests including M8 UX/packaging checks and M10 release assurance tests).
- Added SHA-pinned, least-privilege GitHub Actions workflows (`.github/workflows/ci.yml` and `.github/workflows/security.yml`) covering `ubuntu-24.04` (Python `3.9`), `ubuntu-latest` (Python `3.10–3.13`), and `macos-latest` (`3.9–3.13`) with Node 24 v7 Actions (`checkout`, `setup-python`, `upload-artifact`) and live Linux `bubblewrap` sandbox verification.
- Added `omnicli/__main__.py`, `setup.py` PEP 621 / `setuptools<61` dual-compatibility shim (with `project_urls` & license metadata parity), and `MANIFEST.in` (shipping `LICENSE`, `README.md`, `CHANGELOG.md`, `CONTRIBUTING.md`, `SECURITY.md`, `pyproject.toml`, `setup.py`, and `office_assets/*` in `sdist` and `omnicli-2.0.0-py3-none-any.whl`).
- Published [SECURITY.md](SECURITY.md), [CONTRIBUTING.md](CONTRIBUTING.md), [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md), [docs/COMPATIBILITY.md](docs/COMPATIBILITY.md), [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md), and [docs/engineering/SECURITY_ASSESSMENT.md](docs/engineering/SECURITY_ASSESSMENT.md); improved `omnicli` CLI help/examples, `omnicli help [command]`, clean `--json` stdout error routing, dynamic `NO_COLOR`/`FORCE_COLOR` support, WCAG AA contrast & accessibility in `omnicli office`, and standardized `OmniCLI` branding.
