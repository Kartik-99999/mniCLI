# Security Threat Model & Architecture Assessment

**System:** OmniCLI (`omnicli` v2.0.0) — Python 3.9+ standard-library-only multi-AI CLI orchestrator  
**Primary Model / Supervisor:** Gemini 4 Hydrogen  
**Auditing Subagents:** `security_engineer`, `red_team_specialist`  
**Methodologies:** STRIDE Threat Modeling, OWASP ASVS concepts, Trail of Bits *Sharp Edges* & *Fail-Open Defaults* analysis.

---

## 1. System Scope & Trust Boundaries

OmniCLI orchestrates multiple external AI provider CLIs (`claude`, `codex`, `agy`, `muse`, custom adapters), runs project verification commands (`verify`), manages Git worktrees/checkpoints, exposes a local HTTP live dashboard (`omnicli office`), generates shareable exports (`omnicli export`), and runs declarative multi-step pipelines (`omnicli run`, `recipes`).

| Boundary | Untrusted / Lower-Privilege Side | Protected / Higher-Privilege Side | Primary Code Paths |
|---|---|---|---|
| **TB1** | AI outputs (Lead JSON, Chat `ACTION:`, worker replies influenced by untrusted repos) | Host OS, `safecmd` verify runner, `omnicli` subcommands, filesystem | `safecmd.py`, `conductor.py`, `commands/chat.py`, `commands/review.py`, `workflows.py` |
| **TB2** | Child AI CLIs, build/test runners, probed executables | Host env secrets (`AWS_*`, `GITHUB_TOKEN`, `SSH_AUTH_SOCK`), `OMNICLI_HOME` | `agents.py`, `engine.py`, `commands/usage.py`, `scanner.py`, `commands/visual.py`, `conductor.py` |
| **TB3** | Worker CLIs in `edit` mode & untrusted repo trees/symlinks | Files outside `task.owns`, `.git/hooks/*`, `.git/config`, `.omnicli/team/*`, `$HOME` | `agents.py`, `conductor.py`, `commands/arena.py`, `commands/review.py` |
| **TB4** | Persisted disk files (`config.json`, `agents.json`, `state.json`, `budget.json`, `runs.json`, `recipes/*.json`, logs) | Subprocesses (`git`, `verify`, `sh`, `gh`), worktrees, filesystem writes | `paths.py`, `runs.py`, `settings.py`, `ledger.py`, `budgets.py`, `recipes.py`, `engine.py`, `context.py`, `planner.py`, `commands/{sessions,logs,undo,pr}.py` |
| **TB5** | Browser scripts, local processes, other origins hitting `127.0.0.1:8765` | Local run state, task outputs, `office` API token | `commands/office.py`, `commands/office_assets/*` |
| **TB6** | Logs, exports, terminal outputs containing repo/AI strings | Recipient browsers (`report.html`), Markdown viewers, operator TTY | `commands/export.py`, `commands/logs.py`, `commands/status.py`, `commands/office.py`, `ledger.py` |

### Core Trust Assumptions & Explicit Non-Guarantees
1. **Worktrees/Allowlists Are Not Complete Isolation Boundaries:** Git worktrees separate working trees, NOT OS credentials, IPC, or `.git/hooks` if workers run unsandboxed or can modify `.git/`. Similarly, CLI allowlists (`WORKER_DEV_COMMANDS`, `safecmd`) alone are bypassable unless backed by fail-closed OS sandboxing (`sandbox-exec` on macOS or container/fail-closed refusal elsewhere).
2. **Untrusted Repo Execution Requires Explicit Opt-Out for Unsandboxed Mode:** Running `pytest`, `unittest`, `node --test`, `cargo test`, or `npm test` inherently runs repository code. Default `verify_sandbox=True` MUST fail closed rather than silently falling back to unsandboxed execution (`safecmd.py:653-658`).
3. **Host OS Security Boundary:** Multi-user host isolation relies on UNIX UID boundaries; all `OMNICLI_HOME` and project artifacts storing prompts, logs, outputs, tokens, or history must enforce owner-only permissions (`0o700` directories / `0o600` files).

---

## 2. STRIDE Threat Analysis

| STRIDE Class | Confirmed Concrete Threats | Code Evidence | Planned Control (M1) |
|---|---|---|---|
| **Spoofing** | Forged/reused `pid: 1` locks out `undo`/`resume`; static cross-session `office_key` & URL fragment leaks in argv/history; unescaped ANSI/OSC terminal spoofing | `runs.py:80-91`, `office.py:79-103`, `logs.py:544,619`, `chat.py:897`, `conductor.py:1993` | Return `False` on `PermissionError` in `pid_alive` + lockfile checks; owner-only `0o600` persistent `~/.omnicli/office_key` scrubbed from URL hash; centralized `sanitize_terminal_text()` |
| **Tampering** | Crafted `state.json` (`task.id`, `task.workspace`, `task.owns`) & worker-writable `budget.json`; symlink targets overwritten by direct `write_text` / static `.tmp`; `verify` sandbox writing `.git/hooks/` or `~/.npm`/`~/.cache` | `conductor.py:96-98,1096-1115,1277-1343`, `budgets.py:8-31`, `safecmd.py:293-294`, `export.py:984-985`, `settings.py:125` | Schema-validate `state.json` on load; keep budgets tamper-resistant / monotonically clamped; `O_NOFOLLOW` + `mkstemp` atomic writes; deny `.git`/`.omnicli`/global cache writes in SBPL |
| **Repudiation** | Un-locked JSONL ledger mutations; unverified mid-run budget edits erasing limits | `ledger.py:44-50`, `conductor.py:989-993` | Cross-process `fcntl.flock` + monotonic budget enforcement |
| **Information Disclosure** | Full `os.environ` leakage in `engine`, `usage`, `scanner`, `visual`, `_git`; unredacted `export.py`, `quota_resets.json`, `office /snapshot` fields; weak redaction regexes; symlink reads in `review.py`, `list_tree`, `logs.py`, `safecmd._FREE_ARGS`; `0o644` file modes; CLI argv prompt visibility (`ps`) | `engine.py:139`, `usage.py:256-259`, `scanner.py:144-151`, `export.py:278-347`, `office.py:106-125,196-204`, `ledger.py:196,216-225`, `review.py:173-194`, `agents.py:116-176,375` | Route all subprocesses through `security.filtered_env()`; redact across exports/logs/snapshots/ledger; enforce symlink containment (`resolve_within(..., reject_symlinks=True)`); enforce `0o700`/`0o600`; prefer prompt files/stdin |
| **Denial of Service** | Pre-timeout blocking `readline` / stderr deadlock; unbounded log/diff reads in `export.py`/`logs.py`/`safecmd.py`; unbounded HTTP threads without timeouts | `engine.py:163`, `safecmd.py:317,333`, `export.py:208`, `logs.py:371,611`, `office.py:225,255` | Bounded byte reads (`safe_read_text`, bounded selector streaming in M2), HTTP socket timeouts & thread bounds |
| **Elevation of Privilege** | Fail-open `verify` sandbox on non-macOS; `safecmd` flag smuggling (`go -exec=`, `deno -A`, `npm --script-shell=`, `make`, `sort -o`, `python3 -I -m`); `shell=True` + 3-pass `{prev}`/`expandvars` RCE; `planner.py` `b64_write_cmd` breakout; host `git` running `.git/hooks/`/`core.fsmonitor`/`diff.external`; unvalidated `agents.json` & fail-open `effort_supported()` | `safecmd.py:52-63,176-232,284-302,352`, `engine.py:150-152,200,273`, `context.py:40-55`, `planner.py:18-26`, `recipes.py:224,235`, `conductor.py:1118-1119`, `agents.py:242-256,311` | Fail-closed sandbox enforcement; strict `safecmd` flag allowlists & symlink checks; remove raw `shell=True` / cascading expansion / `b64_write_cmd` Python breakout; harden `safe_git_argv` & `validate_agent_override` |

---

## 3. Implemented Security Architecture (M1 Completed & Verified)

All security-critical primitives are centralized in a single Python 3.9 stdlib module (`omnicli/security.py`) with zero third-party dependencies (`SECURITY.md` documents the public policy & disclosure guarantees):

1. **Identity & Input Validation:** `validate_safe_id`, `sanitize_id_token`, `validate_agent_override` (checks `readonly`, `edit`, `base_args`, `args`, `model_args`, `effort_args`, `add_dir_args`, `image_args`), `validate_loaded_state` (validates tasks, `owns`, `.git`/`.omnicli` exclusions, `worktrees` containment, `protected_paths`).
2. **Symlink-Safe Path Containment:** `has_symlink_component` (with macOS `/tmp`, `/var`, `/etc` OS-prefix normalization), `resolve_within(..., reject_symlinks=True)`, `is_within`, `safe_read_text(..., max_bytes=..., root=..., reject_symlinks=True)`.
3. **Private Owner-Only Persistence:** `ensure_private_dir(0o700)`, `verify_owner_and_perms`, `atomic_write_text(mode=0o600, root=..., reject_symlinks=True)` (enforcing pre-mkdir parent symlink checks), `atomic_write_json`, `append_jsonl_locked` (`RLock` + `fcntl.flock`).
4. **Centralized Secret & PII Redaction:** `redact_secrets(text, redact_paths=..., redact_emails=...)` (ordered before path/entropy regexes, covering JSON/quoted values, `X-OmniCLI-Key`/`Authorization` headers, PEM keys, credentialed/passwordless URIs, schemeless proxy credentials, webhooks, cloud/AI tokens, JWTs), `redact_structure(...)`.
5. **Subprocess & Git Safety:** `filtered_env(...)` (removes `OMNICLI_*` unless explicitly `allow_fake_env` for `OMNICLI_FAKE_*`, strips proxy creds, sanitizes `PATH`, blocks `DANGEROUS_ENV_VARS` like `LD_PRELOAD`/`DYLD_*`/`PYTHONPATH`/`NODE_OPTIONS`/`GIT_*`), `safe_git_argv(...)` (`protocol.file.allow=never`, `-c core.hooksPath=/dev/null`, `-c core.fsmonitor=false`, `-c credential.helper=`, `--no-ext-diff --no-textconv` on `diff`/`show`/`log`), `safe_git_env()`, `gitutil.safe_rev`.
6. **Dashboard, Export & Verification Hygiene:** `office.py` fail-closed `403` without key, `Host`/`Origin`/`Sec-Fetch-Site` enforcement, byte-exact SHA-256 `script-src` CSP (`style-src 'self' 'unsafe-inline'` strictly scoped for dynamic scene CSS), `export.py` zero-JS CSP + escaped Markdown, `safecmd.py` fail-closed verification sandbox (macOS `sandbox-exec` + Linux `bwrap` with `$HOME`/`/tmp`/`.git`/`.omnicli` protection), and `sanitize_terminal_text()`.

---

## 4. Documented Residual Risks

1. Explicit user opt-outs (`verify_sandbox=false`, `verify_policy=trust`, `--add-dir` overrides) remain user-authorized execution choices; M1 guarantees they never activate silently and emit explicit warnings.
2. On Linux/non-Darwin hosts without `bwrap` installed (or inside restricted outer macOS containers blocking nested `sandbox-exec`), default `verify_sandbox=True` **fails closed** (exit `126`) rather than silently falling back to unsandboxed execution (`verify_sandbox=false` opt-out required).
3. Autonomous workers running project interpreters/test runners execute repository code inside their workspace; OS-level verify sandboxing + worktree scope checks + strict `.git/` & `.omnicli/` write protection + symlink staging rejection provide defense in depth.
4. Markdown exports are protected against raw HTML injection, code-span newline breakouts, table-cell pipe breakouts, and dangerous `javascript:`/`vbscript:`/`data:` inline links; defense-in-depth assumes downstream Markdown viewers do not enable unsafe raw HTML/URI extensions.

---

## 5. M10 Deep Adversarial Verification & Hardening Closures (`G04`)

Independent M10 specialist audits (`security_engineer` `e15c00ad`, `red_team_specialist` `e9a4efa3`, `systems_concurrency_engineer` `c100230e`, `qa_engineer` `e914bed3`) identified and closed additional edge-case escape vectors:

1. **`safecmd.py` Argument & Sandbox Hardening:** Blocked GNU `getopt_long` 3+ char prefix abbreviations via explicit flag allowlisting (`_SAFE_LONG_FLAG_ALLOWLIST`), added `sqlite3` to `RISKY_MODULES`, tightened `npx`/`mocha`/runner/`ruff format`/`-D` JVM prop/`python`/`node` script checks, blocked `@response` & embedded URI schemes, fixed case-insensitive `.git`/`.omnicli` path checks, added macOS SBPL read denial for `.omnicli` & `.cargo/config.toml`, added Linux `bwrap` `.cargo/config.toml` & symlinked dotfile `/dev/null` masking (with `.git`/`.omnicli` remounted read-only), and rejected `Path.home()` / ancestor dirs as sandbox roots.
2. **Override, Env, Lock & Redaction Hardening (`security.py`, `agents.py`, `context.py`, `engine.py`):** Expanded `DANGEROUS_ADAPTER_FLAGS` (`--full-auto`, `danger-full-access`, `--mode yolo`, `dontAsk`, `bypassPermissions`, `--allowedTools */Bash(*)`), stripped internal `_`-prefixed keys in `validate_agent_override()`, blocked `HOME`/`SHELL`/`BASH_FUNC_*`/`CARGO_TARGET_*` and templated `PATH` in `step.env` and `agent_env(None)`, fixed `#`-comment quoting desync and `{prev}` as `argv[0]`, hardened `file_lock` (`O_NONBLOCK` + owner UID/symlink verification), fixed CWD relative-path symlink false positives, and expanded secret redaction for JSON auth headers, `*_TOKEN`, schemeless proxies, and malformed proxy ports (`ValueError` fail-closed).
3. **Git Config, Monorepo Scope & Persistence (`conductor_git.py`, `conductor_execution.py`, `conductor_tasks.py`, `storage.py`, `commands/*`):** Added untrusted local `.git/config` rejection (`filter.*`, `merge.*.driver`, `core.worktree`, root mismatch), `_repo_prefix` monorepo alignment for `uncommitted_paths`, relative `--relative` symlink staging checks, fail-closed refused `verify` approval gates, `.config`/`.docker`/`.claude`/`.codex` subdir blocking in `resolve_add_dirs()`, deterministic atomic `os.link`-based `storage.quarantine_corrupt_file()`, fail-closed `update_json_locked`, and `0o600`/project-root mode safety in `visual.py`/`chat.py`/`_export_gather.py`.
