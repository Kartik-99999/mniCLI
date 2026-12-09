# Performance & Benchmark Results Log

All measurements were collected directly on macOS `arm64` (`Python 3.9.6`) with isolated `OMNICLI_HOME` temp directories using [`scripts/benchmark.py`](../../scripts/benchmark.py), `-X importtime`, `cProfile`, and `tracemalloc`. No numbers are fabricated.

---

## Baseline Observations (Pre-M5 vs Post-M5 Reproducible Measurements)

| Workload / Metric | M5 Baseline | Post-M5 Measured (`scripts/benchmark.py`) | Speedup / Delta | Optimization Applied |
|---|---|---|---|---|
| CLI cold start (`bin/omnicli --no-banner --version`, median of 8) | `68.87 ms` | `20.96 ms` (`min 20.40`, `max 21.18 ms`) | **3.29x faster (-69.6%)** | `omnicli/cli.py`: PEP 562 lazy `__getattr__`, `--version` fast path, lazy `CliScanner()` instantiation |
| `import omnicli.cli` cumulative import time (`-X importtime`) | `27.29 ms` | `7.79 ms` | **3.50x faster (-71.5%)** | Deferred `engine`, `dag`, `runtime_proc`, `planner`, `recipes`, `scanner` out of CLI startup |
| `security.redact_secrets` (1 MiB clean build/log text) | `181.06 ms` | `35.19 ms` | **5.15x faster (-80.6%)** | Precompiled `_TILDE_PATH_RE`, fast substring gates (`_KV_HINT_TOKENS`, `_CLI_FLAG_HINT_TOKENS`), lazy quantifier in `_KV_SECRET_RE` |
| `security.redact_secrets` (1 MiB mixed secrets/paths/emails) | `179.04 ms` | `45.87 ms` (mixed path/email/Bearer/sk-proj) | **3.90x faster** | Avoids redundant `_KV_SECRET_RE` / `_PEM_RE` / `_WEBHOOK_RE` passes when markers absent |
| `security.sanitize_terminal_text` (1 MiB dirty ANSI/CR log) | `5.97 ms` | `3.36 ms` | **1.78x faster (-43.7%)** | Verified tight loop overhead reduction |
| `ledger.skill_rankings` (5k outcomes + 10k ledger rows) | `130.44 ms` | `112.68 ms` | **-13.6%** | Single-pass `_all_agent_reliabilities` (`O(M)`), precomputed decay rates, `{` JSONL fast skip |
| `ledger.score_candidates` (5k outcomes + 10k ledger rows) | `125.01 ms` | `108.52 ms` | **-13.2%** (`752k -> 572k` calls in `cProfile`) | `cand_set` `O(1)` lookup, single-pass reliability, `_decay_weight_fast` |
| `_logs_parse.collect_entries` (150 log files, 50 tasks) | `29.17 ms` | `3.98 ms` | **7.33x faster (-86.4%)** | Validated `logs_dir` symlink safety upfront; switched to `os.scandir` + filename-first filtering |
| `dag.validate_and_build` (200-step DAG) | `0.30 ms` | `0.29 ms` | Baseline already optimal | Preserved Kahn topological validation |
| `dag.run_dag` (200 steps, parallel=True, max_workers=4) | `4.93 ms` | `4.61 ms` | Baseline already optimal | Preserved event-driven thread pool scheduling |
| `_status_snapshot.build_snapshot` (50 tasks, 150 logs) | `3.80 ms` | `3.02 ms` | **-20.5%** | Combined with fast log parsing & reduced per-task checks |
| Full host test suite (`unittest discover -s tests`) | `58.237s` (`542` tests, M0) | `48.940s` (`614` tests, M5) | **16.0% faster despite +72 tests** | Cumulative lazy CLI + redaction + ledger + log scanning speedups |

---

## Post-M9 Re-Verification (`scripts/benchmark.py`, macOS arm64 Python 3.9.6)

Re-executed directly on the final M9 working tree:

- **CI Schema Gate Run (`--runs 3 --json` -> `scripts/ci_checks.py --check-bench`):** **`[PASS]`**
  - `cli_cold_start`: `median 26.43 ms` (`min 26.22 ms`, `max 26.43 ms`)
  - `redact_plain_1mb_ms`: `38.45 ms` | `redact_secret_1mb_ms`: `50.45 ms` | `sanitize_terminal_1mb_ms`: `3.77 ms`
  - `ledger_rankings_5k_10k_ms`: `124.85 ms` | `ledger_score_candidates_5k_10k_ms`: `118.52 ms` (`ledger_peak_kb: 18884.9`)
  - `dag_validate_200_ms`: `0.32 ms` | `dag_run_parallel_200_ms`: `3.87 ms` | `status_snapshot_50_tasks_ms`: `3.39 ms` | `collect_logs_150_files_ms`: `4.19 ms`
- **Extended Run (`--runs 8 --json`):**
  - `cli_cold_start`: `median 25.22 ms` (`min 24.88 ms`, `max 25.81 ms`, still ~`2.73x` faster than the `68.87 ms` pre-M5 baseline)
  - `redact_plain_1mb_ms`: `37.5 ms` | `redact_secret_1mb_ms`: `50.91 ms` | `sanitize_terminal_1mb_ms`: `3.8 ms`
  - `ledger_rankings_5k_10k_ms`: `122.66 ms` | `ledger_score_candidates_5k_10k_ms`: `118.52 ms` (`ledger_peak_kb: 18884.9`)
  - `dag_validate_200_ms`: `0.32 ms` | `dag_run_parallel_200_ms`: `3.8 ms` | `status_snapshot_50_tasks_ms`: `3.38 ms` | `collect_logs_150_files_ms`: `4.19 ms`

---

## Reproducing Benchmarks Locally

```bash
PYTHONPATH=. /Library/Developer/CommandLineTools/usr/bin/python3 scripts/benchmark.py --runs 8 --json
```

All benchmark workloads run inside isolated temporary `OMNICLI_HOME` directories and clean up automatically in `finally` blocks without reading `~/.omnicli` or contacting external services.
