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
2. **Untrusted Repo Execution Requires Explicit Opt-Out for Unsandboxed Mode:** Running `pytest`, `unittest`, `node --test`, `cargo test`, or `npm test` inherently runs repository code. Default `verify_sandbox=True` MUST fail closed rather than silently falling back to unsandboxed execution (`safecmd.py:286-287`).
3. **Host OS Security Boundary:** Multi-user host isolation relies on UNIX UID boundaries; all `OMNICLI_HOME` and project artifacts storing prompts, logs, outputs, tokens, or history must enforce owner-only permissions (`0o700` directories / `0o600` files).

---

## 2. STRIDE Threat Analysis

| STRIDE Class | Confirmed Concrete Threats | Code Evidence | Planned Control (M1) |
|---|---|---|---|
| **Spoofing** | Forged/reused `pid: 1` locks out `undo`/`resume`; static cross-session `office_key` & URL fragment leaks in argv/history; unescaped ANSI/OSC terminal spoofing | `runs.py:80-91`, `office.py:79-103`, `logs.py:544,619`, `chat.py:897`, `conductor.py:1993` | Return `False` on `PermissionError` in `pid_alive` + lockfile checks; per-session ephemeral `office` token scrubbed from URL hash; centralized `sanitize_terminal_text()` |
| **Tampering** | Crafted `state.json` (`task.id`, `task.workspace`, `task.owns`) & worker-writable `budget.json`; symlink targets overwritten by direct `write_text` / static `.tmp`; `verify` sandbox writing `.git/hooks/` or `~/.npm`/`~/.cache` | `conductor.py:96-98,1096-1115,1277-1343`, `budgets.py:8-31`, `safecmd.py:293-294`, `export.py:984-985`, `settings.py:125` | Schema-validate `state.json` on load; keep budgets tamper-resistant / monotonically clamped; `O_NOFOLLOW` + `mkstemp` atomic writes; deny `.git`/`.omnicli`/global cache writes in SBPL |
| **Repudiation** | Un-locked JSONL ledger mutations; unverified mid-run budget edits erasing limits | `ledger.py:44-50`, `conductor.py:989-993` | Cross-process `fcntl.flock` + monotonic budget enforcement |
| **Information Disclosure** | Full `os.environ` leakage in `engine`, `usage`, `scanner`, `visual`, `_git`; unredacted `export.py`, `quota_resets.json`, `office /snapshot` fields; weak redaction regexes; symlink reads in `review.py`, `list_tree`, `logs.py`, `safecmd._FREE_ARGS`; `0o644` file modes; CLI argv prompt visibility (`ps`) | `engine.py:139`, `usage.py:256-259`, `scanner.py:144-151`, `export.py:278-347`, `office.py:106-125,196-204`, `ledger.py:196,216-225`, `review.py:173-194`, `agents.py:116-176,375` | Route all subprocesses through `security.filtered_env()`; redact across exports/logs/snapshots/ledger; enforce symlink containment (`resolve_within(..., reject_symlinks=True)`); enforce `0o700`/`0o600`; prefer prompt files/stdin |
| **Denial of Service** | Pre-timeout blocking `readline` / stderr deadlock; unbounded log/diff reads in `export.py`/`logs.py`/`safecmd.py`; unbounded HTTP threads without timeouts | `engine.py:163`, `safecmd.py:317,333`, `export.py:208`, `logs.py:371,611`, `office.py:225,255` | Bounded byte reads (`safe_read_text`, bounded selector streaming in M2), HTTP socket timeouts & thread bounds |
| **Elevation of Privilege** | Fail-open `verify` sandbox on non-macOS; `safecmd` flag smuggling (`go -exec=`, `deno -A`, `npm --script-shell=`, `make`, `sort -o`, `python3 -I -m`); `shell=True` + 3-pass `{prev}`/`expandvars` RCE; `planner.py` `b64_write_cmd` breakout; host `git` running `.git/hooks/`/`core.fsmonitor`/`diff.external`; unvalidated `agents.json` & fail-open `effort_supported()` | `safecmd.py:52-63,176-232,284-302,352`, `engine.py:150-152,200,273`, `context.py:40-55`, `planner.py:18-26`, `recipes.py:224,235`, `conductor.py:1118-1119`, `agents.py:242-256,311` | Fail-closed sandbox enforcement; strict `safecmd` flag allowlists & symlink checks; remove raw `shell=True` / cascading expansion / `b64_write_cmd` Python breakout; harden `safe_git_argv` & `validate_agent_override` |

---

## 3. Target Security Architecture (`omnicli/security.py` + Module Controls)

All security-critical primitives are centralized in a single Python 3.9 stdlib module (`omnicli/security.py`) with zero third-party dependencies:

1. **Identity & Input Validation:** `validate_safe_id`, `sanitize_id_token`, `validate_agent_override`, `validate_loaded_state`.
2. **Symlink-Safe Path Containment:** `has_symlink_component`, `resolve_within(..., reject_symlinks=True)`, `is_within`, `safe_read_text(..., max_bytes=...)`.
3. **Private Owner-Only Persistence:** `ensure_private_dir(0o700)`, `verify_owner_and_perms`, `atomic_write_text(mode=0o600)`, `atomic_write_json`, `append_jsonl_locked`.
4. **Centralized Secret & PII Redaction:** `redact_secrets(text, redact_paths=..., redact_emails=...)`, `redact_structure(...)` covering PEM private keys, credentialed URIs/DSNs, Slack/Discord webhooks, AWS (`AKIA`/`ASIA`), GitHub (`gh*`/`github_pat_`), GitLab (`glpat-`), Stripe (`sk_live_`/`rk_live_`), AI/cloud keys (`sk-`, `AIza`, `ya29.`), npm/PyPI/HF/Vault/SendGrid/DO/Twilio, JWTs, `Bearer`/`Basic` auth headers, CLI flag tokens, and key-value assignments.
5. **Subprocess & Git Safety:** `filtered_env(...)` (removes `OMNICLI_*`, strips credentials from proxy URLs, blocks `DANGEROUS_ENV_VARS` like `LD_PRELOAD`/`DYLD_*`/`PYTHONPATH`/`NODE_OPTIONS`/`GIT_*`), `safe_git_argv(...)` (`protocol.file.allow=never`, `-c core.hooksPath=/dev/null`, `-c core.fsmonitor=false`, `-c diff.external=`), `safe_git_env()`.
6. **Terminal Hygiene:** `sanitize_terminal_text()` stripping ANSI/OSC escapes and control chars on CLI displays.

---

## 4. Documented Residual Risks

1. Explicit user opt-outs (`verify_sandbox=false`, `verify_policy=trust`, `--add-dir` overrides) remain user-authorized execution choices; M1 guarantees they never activate silently and emit explicit warnings.
2. On Linux/non-Darwin hosts, Python 3.9 stdlib lacks built-in syscall/namespace isolation without external tools (`bwrap`). Default `verify_sandbox=True` will **fail closed** (exit 126) unless a supported OS sandbox (`sandbox-exec` on macOS, or vetted container/user opt-out `verify_sandbox=false` where appropriate) is configured.
3. Autonomous workers running project interpreters/test runners (`pytest`, `node`, `muse --approval-mode never`) execute repository code when writing/testing files; OS-level worker/verify sandboxing + worktree separation + strict `.git/` write blocking form the defense-in-depth boundary.
