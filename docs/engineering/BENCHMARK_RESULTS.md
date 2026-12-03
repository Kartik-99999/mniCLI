# Performance & Benchmark Results Log

## Baseline Observations (M0)

No synthetic timing claims or production micro-benchmarks have been executed yet (scheduled systematically for **M5 — Performance engineering and scalability**). Observed M0 execution timings:

| Measurement | Condition | Observed Result | Notes |
|---|---|---|---|
| Full baseline test suite (542 unit/integration tests) | Unsandboxed macOS host (`Python 3.9.6`) | `58.237s` total wall time | Baseline for regression & parallel test speedups |
| Full baseline test suite (542 tests) | Restricted terminal sandbox | `55.474s` total wall time | 25 nested-sandbox failures + 2 bind errors (env limit) |

## M5 Target Metrics (To Be Measured & Verified)

1. `omnicli --no-banner --version` cold startup latency & import graph footprint (`python3 -X importtime`)
2. `omnicli status --json` and `omnicli logs` latency across populated ledger/run histories
3. `ExecutionEngine` DAG layer scheduling and subprocess spawn overhead
4. `Conductor` workspace discovery/worktree setup and prompt assembly overhead
5. Secret redaction / regex compilation reuse cost across high-volume outputs
