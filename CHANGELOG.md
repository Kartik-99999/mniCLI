# Changelog

All notable changes to **OmniCLI** (`https://github.com/Kartik-99999/mniCLI`) are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [2.0.0] - 2026-12-09 (Engineering Transformation Branch)

### Security
- Centralized security controls in `omnicli/security.py` (`filtered_env()`, fail-closed symlink & workspace containment `resolve_within`, owner-only `0o700`/`0o600` atomic persistence `atomic_write_text`, file locking, HTTP security headers, and pattern-based secret redaction).
- Enforced fail-closed OS verification sandboxing (`verify_sandbox=true` default) using macOS `sandbox-exec` and Linux `bubblewrap` (`bwrap`), plus strict `safecmd.py` AST parsing and short/long/colon/bundled flag checks.
- Hardened host `git` invocations (`core.hooksPath=/dev/null`, `core.fsmonitor=false`, `credential.helper=`, `protocol.file.allow=never`, `protocol.ext.allow=never`) and symlink/traversal rejection on worktree merges, log collection, diffs, and exports.
- Hardened `omnicli office` localhost server with strict loopback `Host` / `Origin` / `Sec-Fetch-Site` validation, SHA-256 `script-src` CSP, `X-OmniCLI-Key` authentication, and URL fragment key scrubbing.
- Published [SECURITY.md](SECURITY.md) and threat assessment ([docs/engineering/SECURITY_ASSESSMENT.md](docs/engineering/SECURITY_ASSESSMENT.md)).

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
- Expanded unit/integration/security/concurrency regression tests across `tests/test_*.py` (`652` total tests including M8 UX/packaging checks).
- Added SHA-pinned, least-privilege GitHub Actions workflows (`.github/workflows/ci.yml` and `.github/workflows/security.yml`) covering `ubuntu-latest` and `macos-latest` across Python `3.9–3.13`. *(Note: remote hosted CI runs trigger upon push/PR when Actions is enabled.)*
- Added `omnicli/__main__.py` (`python3 -m omnicli`), `setup.py` PEP 621 / `setuptools<61` dual-compatibility shim, and `MANIFEST.in` so legacy `setuptools 58.0.4` `--no-build-isolation` wheel & sdist builds include metadata, entry points, and `office_assets/*` cleanly (`omnicli-2.0.0-py3-none-any.whl`).
- Improved `omnicli` CLI help/examples, `omnicli help [command]`, clean `--json` stdout error routing, dynamic `NO_COLOR`/`FORCE_COLOR` support, WCAG AA contrast & keyboard/screen-reader accessibility in `omnicli office`, and standardized `OmniCLI` branding alongside documentation ([CONTRIBUTING.md](CONTRIBUTING.md), [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md), [docs/COMPATIBILITY.md](docs/COMPATIBILITY.md), [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md)).
