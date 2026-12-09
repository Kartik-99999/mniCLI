# Security Policy & Architecture

OmniCLI orchestrates multiple AI coding CLIs alongside project build/test commands on local developer machines. Security controls prioritize **fail-closed defaults**, **least-privilege subprocess boundaries**, and **explicit opt-outs**.

---

## Core Security Guarantees & Trust Boundaries

1. **OS-Enforced Verification Sandbox (`verify_sandbox=true`, default):**
   - `safecmd` parses verification commands once (without `/bin/sh`) into an explicit AST and validates allowed executables, flags, and project-contained paths.
   - Because build/test runners (`pytest`, `unittest`, `node --test`, `npm test`, `cargo test`) inherently run project code, `verify_sandbox=true` executes verification inside an OS sandbox (`sandbox-exec` on macOS, `bubblewrap` `bwrap` on Linux).
   - **Fail-Closed Guarantee:** If `verify_sandbox=true` and no supported OS sandbox is active on the current host, verification commands refuse to execute (`exit 126`) rather than silently running unsandboxed. Users operating inside an external container/VM may explicitly opt out via `omnicli config set verify_sandbox false`.

2. **Isolated Child Environments:**
   - External AI CLIs, verification commands, git subprocesses, and pipeline steps run with an allowlisted environment (`omnicli.security.filtered_env()`).
   - Sensitive host credentials (cross-vendor API keys, cloud credentials, `SSH_AUTH_SOCK` except safe git remotes, `OMNICLI_HOME`) and interpreter/linker hijack variables (`LD_PRELOAD`, `DYLD_INSERT_LIBRARIES`, `PYTHONPATH`, `NODE_OPTIONS`, `GIT_EXTERNAL_DIFF`, etc.) are stripped. Proxy URLs have embedded userinfo stripped before propagation.

3. **Git & Worktree Integrity:**
   - Host `git` calls disable untrusted repository hooks, filesystem monitors, and credential helpers (`core.hooksPath=/dev/null`, `core.fsmonitor=false`, `credential.helper=`, `protocol.file.allow=never`, `protocol.ext.allow=never`), and add `--no-ext-diff --no-textconv` on `diff`/`show`/`log`.
   - Symlinks outside workspace boundaries are rejected when scanning directory trees, gathering review excerpts, validating verification targets, reading task logs, or merging isolated worktrees (including renamed `R`/`C` symlink records).
   - Multi-worker `task.owns` and `protected_paths` reject `.git/`, `.omnicli/`, and path traversals, and worktree/shared-checkout edits are verified against scopes cleanly.

4. **Owner-Only Persistence & Secret Redaction:**
   - `~/.omnicli` directories enforce `0o700` and state/prompt/log/export/config files enforce `0o600` via atomic writes (`mkstemp` + `fsync` + `os.replace`) that refuse symlink overwrites.
   - API keys, PEM private keys, JWTs, HTTP auth headers, credentialed DSNs/URLs, and webhook URLs are scrubbed from live dashboard snapshots, exports (`md`/`json`/`html`), team memory lessons, and persisted quota reset errors.

5. **Permission-Preserving AI Invocation:**
   - OmniCLI NEVER passes permission-bypass flags (`--dangerously-skip-permissions`, `bypassPermissions`, `--yolo`, `--dangerously-bypass-approvals-and-sandbox`). Custom agent overrides in `~/.omnicli/agents.json` rejecting these flags are enforced at load time.

6. **Local Live Dashboard (`omnicli office`):**
   - Binds strictly to loopback (`127.0.0.1`), requires `Host` validation, cross-site request guards (`Sec-Fetch-Site` / `Origin`), strict SHA-256 `script-src` CSP (`frame-ancestors 'none'`, `object-src 'none'`, `X-Frame-Options: DENY`), constant-time `X-OmniCLI-Key` authentication, and scrubs URL hash fragments cleanly on load.

---

## Reporting a Vulnerability

Please do not disclose security vulnerabilities in public GitHub issues before coordination. Report issues privately to the repository maintainer with:
- Affected OmniCLI version / commit SHA and OS/Python version.
- Minimal reproduction steps and concrete impact across trust boundaries.
- Suggested remediation or test case if available.
