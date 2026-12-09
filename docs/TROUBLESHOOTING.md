# Troubleshooting Guide

Use `omnicli doctor` first to diagnose install, Git, config, quota, and AI agent issues:

```bash
omnicli doctor
omnicli doctor --check   # probes installed AI CLIs with a tiny prompt
omnicli doctor --fix     # repairs safe local issues (home folder, stale state)
```

---

## Common Issues & Fixes

### 1. Verification fails with `verification sandbox (verify_sandbox=true) is unavailable` (exit code `126`)

- **Cause:** OmniCLI defaults to fail-closed OS sandboxing (`verify_sandbox=true`) for build/test verification commands.
  - On **Linux (Ubuntu 24.04+)**: `bubblewrap` (`bwrap`) is missing or unprivileged user namespaces are blocked by AppArmor (`kernel.apparmor_restrict_unprivileged_userns=1`).
  - On **macOS nested sandboxes**: An outer container/terminal sandbox may forbid nested `sandbox-exec` (`sandbox_apply: Operation not permitted`).
- **Fix (Linux):**
  ```bash
  sudo apt-get install -y bubblewrap
  bwrap --unshare-all --ro-bind / / --dev /dev --proc /proc -- /bin/true
  ```
  On Ubuntu 24.04 with AppArmor enabled, create `/etc/apparmor.d/bwrap` permitting `userns` for `/usr/bin/bwrap` and reload with `sudo apparmor_parser -r /etc/apparmor.d/bwrap`.
- **Opt-out (already-isolated containers/VMs only):**
  ```bash
  omnicli config set verify_sandbox false
  ```

### 2. Building a wheel produces `UNKNOWN-0.0.0` on Python 3.9

- **Cause:** Older system `setuptools < 61.0` (e.g. `setuptools 58.0.4` with `--no-build-isolation`) ignores PEP 621 `[project]` tables in `pyproject.toml`.
- **Fix:** OmniCLI `v2.0.0` includes `setup.py` + `MANIFEST.in` compatibility support, or upgrade build tooling (`python3 -m pip install --upgrade pip build setuptools>=61.0`). Verify cleanly via:
  ```bash
  python3 -m pip wheel --no-deps --no-build-isolation -w dist .
  python3 setup.py sdist --dist-dir dist
  python3 scripts/ci_checks.py --check-dist dist
  ```

### 3. `omnicli office` shows `● LOCKED` (HTTP 403)

- **Cause:** Requests to `/snapshot` require the owner-only `X-OmniCLI-Key` derived from `#key=...` in the URL printed in your terminal (stored at `~/.omnicli/office_key` with `0o600` permissions). Opening `http://127.0.0.1:8765/` without `#key=...` leaves the dashboard locked.
- **Fix:** Copy the full URL printed by `omnicli office` / `omnicli` chat (including `#key=...`), or click **Retry now** after adding `#demo` to preview the UI without a run.

### 4. An AI CLI hits its usage / quota limit mid-run

- **Behavior:** OmniCLI records quota reset timestamps in `OMNICLI_HOME/quota_resets.json` and call history in `OMNICLI_HOME/ledger.jsonl`, pauses scheduling that provider until reset, and fails over to another ready worker/model where configured (`omnicli usage`).
- **Fix:** Run `omnicli usage` to inspect quota reset times, add another configured CLI (`omnicli agents`), or resume after cooldown with `omnicli continue`.

### 5. Git worktree or uncommitted-change stop before execution

- **Behavior:** With `--worktrees` or existing uncommitted edits, OmniCLI snapshots protected files and refuses overlapping task modifications rather than overwriting user work.
- **Fix:** Review checkpoints with `omnicli timeline <run> --diff`, rollback safely via `omnicli undo`, or commit/stash local edits and resume cleanly with `omnicli resume <dir>` (or `omnicli team --resume -d <dir>`).

### 6. ANSI escape codes appear in redirected files or CI logs

- **Fix:** OmniCLI disables colors automatically on non-TTY streams and when `NO_COLOR=1` is set (`export NO_COLOR=1`). Use `--json` (or `--no-banner`) when piping structured output into scripts or `jq`.
