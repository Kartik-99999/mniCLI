# Audit Findings Verification & Remediation Tracker

Baseline verification performed against unmodified `main` (`59615e84d469081b4f9417bef56b357bb197553a`) by Gemini 4 Hydrogen plus `security_engineer`, `red_team_specialist`, and `systems_concurrency_engineer` subagents.

> **Terminology Note:** The labels `SEC-01`..`SEC-05` and `REL-01`..`REL-06` come from the engineering mission brief and correspond directly to the code defects verified below.

---

## 1. Security Findings (`SEC-01` – `SEC-05` + Newly Discovered Risks)

| ID | Mission Defect Summary | Status | Verified Exact Evidence | Target Milestone |
|---|---|---|---|---|
| **SEC-01** | Verification sandbox unavailable without fail-closed enforcement; verify result masking | **CONFIRMED** | `omnicli/safecmd.py:284-302,352` returns `None` outside macOS/`sandbox-exec` and runs unsandboxed even with `verify_sandbox=True`. `omnicli/conductor.py:407-409` treats non-empty `missing_dependency` as `verify_passed=True`. Also macOS SBPL allows writes to `.git/`, `.omnicli/`, `~/.npm`, `~/.cache`, `~/Library/Caches`, `/private/tmp`, and reads `Path.home()` unresolved (`:288`). | **M1** |
| **SEC-02** | General pipeline shell interpolation command injection | **CONFIRMED (Expanded Scope)** | `omnicli/engine.py:150-152,273-275` passes rendered commands to `shell=True`; `omnicli/context.py:34-55` runs 3-pass expansion (`{prev}` -> `{{...}}` -> `os.path.expandvars`) without quoting; `omnicli/planner.py:18-26,171,582,594` embeds raw `filepath`/`project_name` into Python strings & shell commands; `safecmd.py:52-63,176-232` permits flag smuggling (`make`, `go -exec`, `deno -A`, `npm --script-shell`, `sort -o`, `python3 -I -m`). | **M1** |
| **SEC-03** | General execution inherits complete host environment | **CONFIRMED (Expanded Scope)** | `omnicli/engine.py:139` calls `os.environ.copy()`. Also `commands/usage.py:256-259`, `scanner.py:144-151`, `commands/visual.py:89`, `conductor.py:1119`, `commands/undo.py:79-83`, `commands/arena.py:39`, `commands/pr.py:46` bypass `agents.agent_env()`. Meanwhile `agent_env` (`agents.py:406-435`) exposes `OMNICLI_*`, unstripped proxy credentials, and unchecked `env_passthrough` (`LD_PRELOAD`/`DYLD_*`). | **M1** |
| **SEC-04** | Sensitive prompts/transcripts/exports persisted without secret redaction or owner-only permissions | **CONFIRMED (Expanded Scope)** | `paths.py`, `settings.py:125`, `agents.py:563,585,607`, `chat.py:724,1186`, `runs.py` write `0o644`/`0o755`; `export.py:278-347` exports raw logs/feedback/prompts with zero redaction; `office.py:196-204` redacts only `latest_output`; `office.redact()` & `ledger.sanitize_lesson()` (`ledger.py:216-225`) miss Stripe/Bearer/PEM/DSN/short tokens/AWS secret keys; `ledger.py:196` logs unredacted `quota_resets`. | **M1** |
| **SEC-05** | Worker isolation relies heavily on provider permission systems; git/worktree & symlink escapes | **CONFIRMED (Expanded Scope)** | Workers rely on CLI flags (`claude` permits `python3:*`/`node:*`, `muse` uses `--approval-mode never`); host `git` calls (`conductor.py:1118-1357`, `undo.py`, `arena.py`) omit `-c core.hooksPath=/dev/null` / `fsmonitor=false` / `diff.external=`; `--worktrees` skips `_out_of_scope_changes()` (`conductor.py:1948`); `load_state()` skips `task.id`/`owns`/`workspace` checks (`:1108`); symlinks pass `review._key_file_excerpts`, `list_tree`, `logs.py`, `safecmd._FREE_ARGS`. | **M1** |
| **SEC-NEW-01** | `office.py` fail-open `key=None`, persistent global token & HTTP header gaps | **CONFIRMED** | `omnicli/commands/office.py:79-103,127,155,180-187,225,255`; `office_assets/base.js:307`. | **M1** |
| **SEC-NEW-02** | `engine.py` `step.id`, `recipes.py`, `export.py` path traversal & symlink overwrite | **CONFIRMED** | `omnicli/engine.py:200`; `omnicli/recipes.py:224,235`; `omnicli/commands/export.py:984-985`; `omnicli/agents.py:311,242-256` (`effort_supported` fail-open & unvalidated `agents.json`). | **M1** |

---

## 2. Reliability & Concurrency Findings (`REL-01` – `REL-06` + Newly Discovered Bugs)

| ID | Mission Defect Summary | Status | Verified Exact Evidence | Target Milestone |
|---|---|---|---|---|
| **REL-01** | Blocking subprocess reads prevent timeouts, cause pipe deadlocks & orphan children | **CONFIRMED (Expanded Scope)** | `omnicli/engine.py:150-170,219-250,273-282` reads blocking `stdout.readline()` before `communicate(timeout=...)` (64KB stderr deadlock + up to 2x/unbounded hang), lacks `start_new_session=True`, `DEVNULL` stdin, and `wait()` reap on error. `agents.py:446-465,623` short-circuits `_kill_tree` on leader exit and hits `Popen`-to-`_live_procs` TOCTOU. `safecmd.py:321-344,356` lacks `start_new_session`/PGID kill and leaks early segments on mid-pipeline `which` failure. | **M2** |
| **REL-02** | Circular/unresolved DAG deps fall back to sequential execution; sequential skips dep graph | **CONFIRMED (Expanded Scope)** | `omnicli/engine.py:57-83,316-340,375-443` skips duplicate-ID, missing-dep, self-dep, and cycle rejection; `:329-333` silently emits linear layers on deadlock; `:426-443` ignores `depends_on` in sequential mode; downstream steps run after upstream failure when `on_failure!="abort"`; sibling cancellation missing. `conductor.py:284-292` blindly strips deps on deadlock. | **M2** |
| **REL-03** | Ambiguous `{prev}` / `{{prev}}` & unsynchronized `ExecutionContext` | **CONFIRMED** | `omnicli/context.py:18-56` mutates global `last_step_id` without a lock across concurrent workers, causing race conditions and order-dependent `{prev}` resolution in parallel layers and fan-in nodes; `evaluate_condition` (`:138`) defaults unknown conditions to `True`. | **M2** |
| **REL-04** | Verification pipelines conceal upstream command failures & invert timeouts | **CONFIRMED (Expanded Scope)** | `omnicli/safecmd.py:337` returns only `procs[-1].returncode` (no `pipefail`). Additionally `:370-374` applies `pipe.negate` before checking `status == 124`, turning timed-out commands into exit `0`. | **M2** |
| **REL-05** | Output files collide between concurrent runs; predictable `.tmp` & zero `fcntl.flock` | **CONFIRMED (Expanded Scope)** | `omnicli/engine.py:198-204` & `ai_ensemble.py:17-29` share flat `OMNICLI_HOME/runs/<step.id>.stdout`. Furthermore **zero files** use `fcntl.flock`; fixed `.tmp` names collide in `runs.py:49`, `ledger.py:198`, `profiles.py:40`, `budgets.py:28`, `conductor.py:1078`, `review.py:378,439`, `sessions.py:449,534`, `office.py:93`; `settings.py:125` truncates live `config.json`; `Conductor` mutates `t.*` & `quota_resets`/`down` outside `self.lock`. | **M2** |
| **REL-06** | Disk configuration/state lacks schema, type & range validation and corrupt-file recovery | **CONFIRMED (Expanded Scope)** | `omnicli/settings.py:67-73,96-97` bypasses validation on `load()` and non-string `coerce()`; missing `CHOICES` for `verify_policy` & `memory_scope`; `load_raw()`/`runs._load()`/`budgets` silently return `{}` on corrupt JSON and overwrite user configs on next write. `runs.py`, `ledger.py`, `profiles.py`, `budgets.py`, `conductor.py:1096-1115` crash on malformed field types. | **M2** |
| **REL-NEW-01** | Python 3.9 compatibility bug in `cli.py` + duplicate fallback bug in `engine.py` | **CONFIRMED** | `omnicli/cli.py:153` imports `tomllib` (Python 3.11+ only despite `requires-python = ">=3.9"`). `omnicli/engine.py:184,188` double-runs interpolated `fallback_command` and skips `on_step_finish`; `_print_lock` (`:166`) omits most `print` calls; `_git()` (`conductor.py:1118`) omits stdin/timeout. | **M2** |

---

## 3. Engineering Infrastructure Findings

| Area | Status | Observed Evidence | Target Milestone |
|---|---|---|---|
| GitHub Actions CI/CD workflows | **CONFIRMED MISSING** | No `.github/` directory exists in repository | **M7** |
| Verified coverage reports | **CONFIRMED MISSING** | No coverage tracking or artifact exists | **M6** |
| Published GitHub releases / tags | **CONFIRMED MISSING** | `git tag` empty; no releases (local release prep in M8; remote publish/PyPI only on explicit user authorization) | **M8** |
| Cross-platform compatibility testing | **CONFIRMED MISSING** | Host tests only on macOS arm64 Python 3.9.6; no Linux CI matrix | **M7 / M8** |
| Oversized orchestration modules | **CONFIRMED** | `conductor.py` (2415 lines), `commands/chat.py` (1239), `commands/export.py` (994), `commands/doctor.py` (808), `agents.py` (795), `commands/status.py` (769), `commands/logs.py` (758) | **M3** |
| Dedicated security & contributor docs | **CONFIRMED MISSING** | No `SECURITY.md`, `CONTRIBUTING.md`, `CHANGELOG.md`, or prior `docs/engineering/` | **M0 / M1 / M8** |
| Inconsistent branding & packaging issue | **CONFIRMED** | Repo URL `Kartik-99999/mniCLI`, `pyproject.toml` `cliconnect` script entry, `ai_ensemble.py` `"OmniCLI (cliconnect)"`, `pip wheel --no-build-isolation` under Python 3.9's `setuptools 58.0.4` yields `UNKNOWN-0.0.0` (needs `setuptools>=61.0` build isolation or metadata fix) | **M8** |
