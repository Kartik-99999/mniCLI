# OmniCLI Architecture

OmniCLI is a Python 3.9+ standard-library AI CLI and command-line orchestration platform designed around explicit trust boundaries, deterministic runtime resource management, and clean modular boundaries.

## High-Level Module Architecture

```mermaid
flowchart TD
    CLI["omnicli/cli.py & __main__.py (Lazy Entrypoint + Passthrough)"] --> Commands["omnicli/commands/* (Plugin Commands)"]
    CLI --> Conductor["omnicli/conductor.py (Team Coordinator)"]
    CLI --> Engine["omnicli/engine.py (DAG / Pipeline Runner)"]
    Conductor --> CT["conductor_tasks.py (Graph, Scopes, Verify)"]
    Conductor --> CE["conductor_execution.py (Workers, Pool, Retry)"]
    Conductor --> CP["conductor_prompts.py (Prompts & Reviews)"]
    Conductor --> CG["conductor_git.py (Worktrees, Checkpoints, Diffs)"]
    Conductor --> Agents["omnicli/agents.py (CLI Adapters & Env)"]
    Conductor --> Ledger["omnicli/ledger.py (Usage & Bayesian Routing)"]
    Engine --> DAG["omnicli/dag.py (Validation & Parallel Scheduler)"]
    Engine --> Proc["omnicli/runtime_proc.py (Selectors, PGID, Cancel)"]
    CT --> SafeCmd["omnicli/safecmd.py (AST Parser & OS Sandbox)"]
    SafeCmd --> Proc
    Agents --> Proc
    Commands --> Evals["omnicli/evals.py (Offline Eval Suite)"]
    Security["omnicli/security.py (Sanitize, Redact, Contain, Lock)"] --> SafeCmd
    Security --> Storage["omnicli/storage.py (Atomic JSON & Quarantine)"]
    Security --> Agents
    Security --> CG
```

## Layer Responsibilities

| Layer | Modules | Core Responsibilities |
|---|---|---|
| **CLI & Formatting** | `omnicli/cli.py`, `omnicli/__main__.py`, `omnicli/ui.py`, `omnicli/picker.py` | Lazy subcommand routing, `omnicli help`, typo protection, `--json` stream separation, `NO_COLOR`/`FORCE_COLOR`-aware ANSI rendering. |
| **Plugin Subcommands** | `omnicli/commands/` (`__init__.py`, `agents_cmd.py`, `arena.py`, `budget.py`, `chat.py` + `_chat_*`, `compare.py`, `config_cmd.py`, `doctor.py` + `_doctor_checks.py`, `eval_cmd.py`, `export.py` + `_export_*`, `logs.py` + `_logs_*`, `memory.py`, `models_cmd.py`, `office.py` + `office_assets/*`, `pr.py`, `profiles.py`, `review.py`, `sessions.py`, `skills.py`, `status.py` + `_status_*`, `timeline.py`, `tune.py`, `undo.py`, `usage.py`, `visual.py`) | Self-contained CLI subcommands registering `NAMES`, `add_parser(subparsers)`, and `parser.set_defaults(func=<handler>)` behind stable public facades. |
| **Team Orchestration** | `omnicli/conductor.py`, `conductor_tasks.py`, `conductor_execution.py`, `conductor_prompts.py`, `conductor_git.py`, `omnicli/teamopts.py`, `omnicli/workflows.py`, `omnicli/gitutil.py` | Lead planning, worker parallel scheduling, quota wait/failover, task ownership/protected-path isolation, Git worktrees, safe git rev validation, diff checkpoints, cross-vendor & red-team reviews, human approval checkpoints. |
| **Pipeline Execution & DAG** | `omnicli/engine.py`, `omnicli/dag.py`, `omnicli/context.py`, `omnicli/planner.py`, `omnicli/recipes.py`, `omnicli/scanner.py`, `omnicli/ai_ensemble.py` | Declarative JSON/TOML pipelines, cycle/missing-dep/duplicate-ID rejection, bounded parallel step execution, per-run output isolation (`OMNICLI_RUN_DIR`), safe shell/argv interpolation. |
| **Subprocess & Sandbox Runtime** | `omnicli/runtime_proc.py`, `omnicli/safecmd.py`, `omnicli/security.py` | Non-blocking `selectors` pipe reading, bounded line buffering, monotonic timeouts, process-group tree termination (`start_new_session`), fail-closed `sandbox-exec`/`bwrap` verification wrapper, allowlisted child environments, secret redaction. |
| **State, Routing & Evaluation** | `omnicli/storage.py`, `omnicli/settings.py`, `omnicli/profiles.py`, `omnicli/runs.py`, `omnicli/budgets.py`, `omnicli/ledger.py`, `omnicli/evals.py`, `omnicli/model_catalog.py`, `omnicli/notifications.py` | Locked atomic persistence (`0o700`/`0o600`), HMAC-protected team budgets, Bayesian category-weighted routing reliability scores, and deterministic offline eval benchmarks. |

## Security Boundaries Summary

See [SECURITY.md](../SECURITY.md) and [docs/engineering/SECURITY_ASSESSMENT.md](engineering/SECURITY_ASSESSMENT.md) for the complete STRIDE threat model and trust-boundary design.
