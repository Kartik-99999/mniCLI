# Contributing to OmniCLI

Thank you for helping improve **OmniCLI** (`https://github.com/Kartik-99999/mniCLI`). This guide documents repository invariants, local test workflows, and review expectations.

## Design & Runtime Invariants

1. **Zero third-party runtime dependencies:** Production code under `omnicli/` must use the Python 3.9+ standard library only (`requires-python >= 3.9`).
2. **Python 3.9 syntax compatibility:** Do not use Python 3.10+ runtime union syntax (`isinstance(x, A | B)`), `match`/`case`, `zip(..., strict=True)`, `datetime.UTC`, or unguarded `tomllib` imports. Include `from __future__ import annotations` when using PEP 604 type annotations.
3. **Zero permission-bypass flags:** Never pass flags such as `--dangerously-skip-permissions`, `bypassPermissions`, `--yolo`, or `--dangerously-bypass-approvals-and-sandbox` to external AI CLIs.
4. **Fail-closed security posture:** `verify_sandbox=true` must refuse execution when no supported OS sandbox is active; never weaken security defaults to make tests pass.
5. **Backward compatibility:** Preserve existing public interfaces in `omnicli/models.py`, the `omnicli/commands/` plugin interface (`NAMES`, `add_parser`, `handler`), `NO_COLOR` support, clean `--json` stdout output, and the legacy `cliconnect` script entry point.

## Local Setup

```bash
git clone https://github.com/Kartik-99999/mniCLI.git omnicli
cd omnicli
python3 -m pip install --no-build-isolation --no-deps -e .
```

You can also invoke OmniCLI without installing globally:

```bash
PYTHONPATH=. python3 -m omnicli --version
./bin/omnicli --version
```

## Verification Checks Before Opening a Pull Request

Run all checks using isolated temporary `OMNICLI_HOME` directories and fake agents (automated tests never require live AI-provider credentials):

```bash
# 1. Bytecode compile + static/security/workflow hygiene audit
python3 -m compileall -q -f omnicli tests scripts bin setup.py
python3 scripts/ci_checks.py

# 2. Full unit and integration test suite
PYTHONPATH=. python3 -m unittest discover -s tests -p "test_*.py" -v

# 3. Critical module coverage measurement & threshold check
python3 scripts/measure_coverage.py --critical-only --json > /tmp/omnicli-cov.json
python3 scripts/ci_checks.py --check-coverage /tmp/omnicli-cov.json --min-critical 85.0

# 4. Reproducible performance benchmark smoke check
python3 scripts/benchmark.py --runs 3 --json > /tmp/omnicli-bench.json
python3 scripts/ci_checks.py --check-bench /tmp/omnicli-bench.json --expected-runs 3
```

### Linux `bubblewrap` Prerequisite

On Ubuntu 24.04+ and similar distributions restricting unprivileged user namespaces (`kernel.apparmor_restrict_unprivileged_userns=1`), install `bubblewrap` and permit unprivileged `userns` for `/usr/bin/bwrap` so sandboxed verification tests in `tests/test_team.py` and `tests/test_security.py` execute rather than failing closed with exit code `126`.

## GitHub Actions & Review Guidelines

- Third-party GitHub Actions in `.github/workflows/` must be pinned to verified 40-character commit SHAs with least-privilege `contents: read` permissions and `persist-credentials: false`.
- Never commit API keys, tokens, credentials, or literal secret-shaped test strings outside isolated concatenation expressions.
- Keep module architecture boundaries clear (see [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)) and document architectural or security changes under `docs/engineering/`.
