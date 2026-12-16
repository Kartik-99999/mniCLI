# Platform & Environment Compatibility Matrix

## Operating Systems

| Platform | Support Status | Sandbox Backend | Notes & Verified Scope |
|---|---|---|---|
| **macOS (`arm64` / `x86_64`)** | **Supported & Host-Verified** | macOS `sandbox-exec` (`Seatbelt`) | Verified across the full host unit/integration suite on macOS arm64 Python `3.9.6` (`Git 2.50.1`). Note: nested outer-sandbox environments (some IDE/agent terminal sandboxes) block `sandbox_apply` and localhost TCP sockets. |
| **Linux (`x86_64` / `arm64`)** | **Supported (`ubuntu-24.04` / `ubuntu-latest` CI)** | `bubblewrap` (`bwrap`) | Process-group signaling, `os.waitid(WNOWAIT)` reaping, `fcntl.flock`, and `bwrap --unshare-all` integration are implemented cleanly in `runtime_proc.py`, `safecmd.py`, and `.github/workflows/{ci,security}.yml`. Ubuntu 24.04+ requires installing `bubblewrap` and permitting `userns` in AppArmor (`/etc/apparmor.d/bwrap`) when `kernel.apparmor_restrict_unprivileged_userns=1`. |
| **Windows (native)** | **Not Supported** | N/A | Process management, file locking, and permission enforcement rely on POSIX `subprocess.Popen(..., start_new_session=True)` (`setsid`) / `os.killpg`, `fcntl.flock`, `chmod` `0o700`/`0o600`, and Unix OS sandboxes. WSL2 Linux with `bubblewrap` can run Linux workflows inside the VM. |

## Python Versions

| Python Version | Status | Notes |
|---|---|---|
| **>=3.9** (`3.9.6` host-verified) | **Verified Minimum Supported** | Uses built-in `_load_toml` fallback (`cli.py`) when `tomllib`/`tomli` are absent, and `setup.py` compatibility shim when `setuptools < 61.0` (`--no-build-isolation`). Tested on `ubuntu-24.04` and `macos-latest` in CI (because `ubuntu-latest` maps to Ubuntu 26.04 without prebuilt Python 3.9). |
| **3.10 – 3.13** | **Supported (CI Matrix + AST-Verified)** | Main CI matrix tests `3.10–3.13` on `ubuntu-latest` + `macos-latest` (and `3.9` on `ubuntu-24.04` + `macos-latest`). `security.yml` tests `["3.9", "3.12"]` (`ubuntu-24.04` for `3.9`, `ubuntu-latest` for `3.12`, plus `macos-latest`), and `benchmark-smoke` runs on `ubuntu-latest` Python `3.12`. `scripts/ci_checks.py` enforces zero Py3.10+-only AST constructs (`X \| Y` runtime unions, `match/case`, `datetime.UTC`, removed `unittest` methods). |

## Packaging & Installation Modes

| Method | Compatibility | Details |
|---|---|---|
| `python3 -m pip install .` | Modern PEP 517 (`pip >= 21.3`, `setuptools >= 61.0`) | Uses `[build-system]` in `pyproject.toml`. |
| `python3 -m pip install --no-build-isolation --no-deps .` | Legacy environments (`setuptools 58.0.4+`) | Supported via `setup.py` fallback + `MANIFEST.in` (`office_assets/*` included cleanly). |
| `python3 -m omnicli` / `./bin/omnicli` | Checkout execution | Runs directly from source with zero third-party dependencies. |

## External AI CLI Integrations

OmniCLI is provider-independent and delegates to local authenticated CLIs configured in `~/.omnicli/agents.json`:
- Built-in adapters: `claude`, `codex`, `agy`, `muse` (plus interactive `me` human teammate).
- Test compatibility baselines recorded against Claude CLI `2.1.332`, Codex CLI `0.172.0`, agy `1.5.18`, and Muse `1.4.24`.
- Automated CI and repository tests run deterministically with offline fake agents (`tests/fake_agent.py`) and never require live provider API keys or paid credits.
