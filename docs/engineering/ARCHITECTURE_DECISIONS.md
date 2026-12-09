# Architecture Decisions Record (ADR Log)

Constraints invariant across every decision: **Python 3.9+ stdlib ONLY at runtime (`requires-python >= 3.9`, zero third-party runtime dependencies)**, **no permission-bypass flags**, **backward-compatible `omnicli.models` dataclasses & `omnicli/commands/` plugin interface**, and **isolated `OMNICLI_HOME` + mock/fake agents in all tests**.

---

### ADR-001: Single Zero-Dependency Central Security Module (`omnicli/security.py`)
- **Context:** Path checking, env filtering, git flags, atomic private file creation, ANSI cleaning, and secret redaction are fragmented across `safecmd.py`, `agents.py`, `office.py`, `ledger.py`, `export.py`, `status.py`, `conductor.py`, and `usage.py`, causing gaps and drift.
- **Decision (M1):** Consolidate all security primitives (`resolve_within`, `safe_read_text`, `atomic_write_*`, `append_jsonl_locked`, `filtered_env`, `safe_git_argv`, `redact_secrets`, `sanitize_terminal_text`, `validate_agent_override`, `validate_loaded_state`) in `omnicli/security.py` using Python 3.9 stdlib only.
- **Consequences:** Single audited trust-boundary enforcement point; trivial to unit test adversarially; removes code duplication across commands.

### ADR-002: Fail-Closed Sandbox & Verification Policy (`omnicli/safecmd.py`, `conductor.py`)
- **Context:** Currently `sandbox_prefix()` returns `None` outside macOS and `run_verify_command` runs commands unsandboxed even when `verify_sandbox=True`; `conductor.py` also treats `missing_dependency` as passing.
- **Decision (M1):** When `sandbox=True` and no supported OS sandbox backend is active (`sandbox-exec` on macOS, or `bwrap` on Linux if explicitly supported & safe), `run_verify_command` MUST fail closed (`126`) with an actionable error recommending explicit opt-out (`verify_sandbox=false`) inside an external container/VM. Tighten SBPL profile (`.git`/`.omnicli` denied, no global `~/.npm`/`~/.cache` writes, resolved `$HOME`), remove `_FREE_ARGS` bypasses (`make`, `sort -o`, flag smuggling), and enforce `pipefail` + timeout precedence in M2.
- **Consequences:** Hostile Linux/misconfigured macOS environments never quietly drop OS isolation. Existing tests running inside nested sandboxes already opt out explicitly (`verify_sandbox="false"`).

### ADR-003: Eliminate Raw `shell=True` + Cascading Expansion in General Pipelines (`engine.py`, `context.py`, `planner.py`)
- **Context:** `ExecutionEngine` runs `shell=True` with unfiltered `os.environ.copy()` after 3-pass unquoted template/env expansion (`{prev}` -> `{{...}}` -> `expandvars`), enabling second-order RCE and host secret disclosure.
- **Decision (M1):** Execute single commands cleanly via `shlex.split` + `shell=False` (`filtered_env()`), switch `render_template` to single-pass expansion removing `os.path.expandvars` over rendered values, require explicit strict-quoted or explicit `shell` opt-in for shell pipelines, fix `b64_write_cmd` in `planner.py` to pass paths via `argv`, and replace `tomllib` usage (`cli.py:153`) with stdlib `re` / Python 3.9 fallback.
- **Consequences:** Breaks arbitrary command injection and `$SECRET` expansion via upstream step outputs while preserving pipeline compatibility.

### ADR-004: Unified `selectors`-Based Process Group Runner & Event-Driven DAG (`runtime_proc.py`, `dag.py`)
- **Context:** Blocking `stdout.readline()` (`engine.py:163`, `agents.py:623`), missing `start_new_session=True` / `killpg` (`engine.py`, `safecmd.py`), and static DAG layers that ignore `depends_on` in sequential mode or fall back sequentially on cycles (`engine.py:329-333`) cause deadlocks, orphan grandchildren, and wrong execution order.
- **Decision (M2):** Build `omnicli/runtime_proc.py` using `selectors.DefaultSelector` + incremental UTF-8 decoding + self-pipe `CancelToken` + PGID reaper (never `preexec_fn` in threads), and `omnicli/dag.py` with strict Kahn validation (cycles/missing-deps/duplicate-IDs fail fast) + unified event-driven ready-queue scheduling + explicit predecessor mapping for deterministic `{prev}`.
- **Consequences:** Deterministic timeouts, zero 64KB pipe deadlocks, clean `Ctrl-C`/`SIGTERM` tree teardown, identical dep enforcement across parallel and sequential execution.

### ADR-005: Cross-Process `fcntl.flock` + Schema-Validated Disk Storage (`storage.py`)
- **Context:** Every persistent store uses in-process locks or none, predictable `.tmp` filenames, direct `write_text` truncations (`settings.py`), and skips type/range checks on load (`settings.py:67-73`, `conductor.py:1108`).
- **Decision (M2):** Centralize `file_lock(sidecar_lock_path)`, `mkstemp` + `fsync` + `os.replace`, `locked_update_json`, and corrupt-file forensic quarantine (`.corrupt-<ts>`) rather than silent `{}` wipe-and-overwrite. Enforce strict schema/type/range validators on `settings`, `runs`, `ledger`, `profiles`, `budgets`, and `state.json`.
- **Consequences:** Concurrent CLI invocations and crashed writers cannot corrupt or silently lose user state/settings.

### ADR-006: Incremental Modular Decomposition Under Stable Public Facades (M3)
- **Context:** `conductor.py` (2534 lines post-M2), `commands/chat.py` (1258), `commands/export.py` (1021), `commands/doctor.py` (811), `commands/status.py` (772), `commands/logs.py` (767), `agents.py` (845), and `security.py` (1043) concentrated planning/prompting, git/worktree management, verification, task execution, and TUI/rendering logic.
- **Decision (M3):** Decompose the 6 largest orchestration/command modules into strict acyclic sibling/private helper submodules (`conductor_{tasks,prompts,git,execution}.py` + `conductor.py` [883 lines]; `commands/_chat_{prompt,tui}.py` + `chat.py` [711]; `commands/_export_{gather,md,html}.py` + `export.py` [197]; `commands/_doctor_checks.py` + `doctor.py` [248]; `commands/_status_{snapshot,render}.py` + `status.py` [176]; `commands/_logs_{parse,view}.py` + `logs.py` [271]), keep `security.py` (1043) and `agents.py` (845) single-file to preserve unified trust boundaries and shared lock/test state, re-export every public/tested symbol via facade `__all__`, exclude `_*.py` from `COMMAND_MODULES`, and resolve patchable hooks (`doctor._hook`, `conductor.tool_report`, `office.status`) dynamically through facades.
- **Consequences:** Clear concern separation without breaking any external import, CLI plugin registration, lazy startup import latency, or `mock.patch` test hook.

### ADR-007: Specialized Subagents & Skill Governance (`docs/engineering/SKILLS_REGISTRY.md`)
- **Context:** Domain-specific security, red-team, concurrency, architecture, QA, CI/CD, UX, and independent review checks require dedicated perspectives.
- **Decision (M0):** External skill repositories (`trailofbits/skills`, `wshobson/agents`, `arjunprabhulal/devops-skills`) are pinned by exact commit SHA in `/Users/kartikbhardwaj/.agents/acquired-skills/`, audited passively (zero script execution), and used to inform 8 read-only specialized subagents supervised by Gemini 4 Hydrogen.

### ADR-008: Provider-Independent Evidence Routing & Offline Evaluations (`ledger.py`, `evals.py`)
- **Context:** `Conductor._pick_worker` selected fallback workers purely by load and registration index without task-category outcome history or regression/reliability signals, and no reproducible offline evaluation harness existed to benchmark agent performance or routing accuracy safely without provider credentials.
- **Decision (M4):** Add Bayesian Laplace-smoothed, exponentially recency-decayed `skill_rankings`, `agent_reliability`, and `score_candidates` in `omnicli/ledger.py` using opaque adapter IDs (neutral `0.50` prior on cold start so tie-breaking preserves caller order with zero hardcoded vendor bias), release `Conductor.lock` around disk reads in `_pick_worker` and `_wait_for_worker`, recover expired `quota_down`/`down` workers cleanly, and add `omnicli/evals.py` + `omnicli/commands/eval_cmd.py` (`omnicli eval`) with isolated fake-agent execution (`_isolate_env`, skipping `quota_resets.json` and `eval_fake` reliability updates), fail-closed JSON/symlink validation, policy compliance verification, explicit `"simulated"`/`"fake"`/`"provider"` source attribution, and `0o600` redacted reports.
- **Consequences:** Routing progressively adapts to observed task success, workflow regressions, and CLI health without hard-coding model rankings, while evaluation benchmarks run deterministically offline and never leak host provider credentials.
