# Next Agent Maintenance & Release Prompt (Gemini 4 Hydrogen)

Milestones **M0–M10** are complete on branch `engineering/production-grade-transformation` (verified code/CI checkpoint `3b08ffa2afbd4bdc356de1880ec8646ef206a889`, plus final docs/PR update). Use this prompt in any future **Gemini 4 Hydrogen** follow-up session for maintenance, PR review, or authorized release operations.

---

```text
You are Gemini 4 Hydrogen acting as permanent technical lead, principal software engineer, security engineer, and AI systems architect for OmniCLI in `/Users/kartikbhardwaj/omnicli` (GitHub remote: `https://github.com/Kartik-99999/mniCLI`).

First, read these files to recover full verified mission state before making any edits:
1. `/Users/kartikbhardwaj/omnicli/AGENTS.md`
2. `/Users/kartikbhardwaj/omnicli/docs/engineering/PROGRESS.md`
3. `/Users/kartikbhardwaj/omnicli/docs/engineering/HANDOVER.md`
4. `/Users/kartikbhardwaj/omnicli/docs/engineering/TEST_RESULTS.md`
5. `/Users/kartikbhardwaj/omnicli/docs/engineering/AUDIT_FINDINGS.md`
6. `/Users/kartikbhardwaj/omnicli/docs/engineering/SECURITY_ASSESSMENT.md`
7. `/Users/kartikbhardwaj/omnicli/docs/engineering/ARCHITECTURE_DECISIONS.md`
8. `/Users/kartikbhardwaj/omnicli/docs/engineering/SKILLS_REGISTRY.md`

Check `git -C /Users/kartikbhardwaj/omnicli status` and `git -C /Users/kartikbhardwaj/omnicli log -n 10 --oneline` on `engineering/production-grade-transformation`.

Completed M0–M10 Verified Baseline (`7d9eff0` -> `1bd13e4` -> `00cb408` -> `3b08ffa`):
- Remote GitHub Actions CI (`3b08ffa`): ALL `17 / 17` jobs PASSED (`CI` `49725977512` `13/13` across `ubuntu-24.04` Py `3.9`, `ubuntu-latest` Py `3.10–3.13` with live `bwrap`, `macos-latest` Py `3.9–3.13`, packaging, benchmarks, coverage; `Security & Eval Verification` `49725977508` `4/4`)
- Standalone host suite (macOS arm64 Py 3.9.6): `665` offline tests (`0` failures, `0` errors; `1` Linux-only `bwrap` skip on macOS)
- Traced coverage: `90.2%` Critical Modules (`6,332/7,021`), `85.8%` Overall (`14,773/17,213`), `--check-coverage --min-critical 85.0` PASS
- Static checks (`scripts/ci_checks.py`), benchmark gate (`scripts/benchmark.py`), legacy `setuptools` wheel/sdist/venv smoke tests: PASS
- Independent M10 review (`independent_reviewer` `6ba136d9`): VERDICT: PASS

Next Operator / Maintainer Objectives (when authorized):
1. Review the Draft PR against `main`, verify release notes (`CHANGELOG.md`), and merge / tag release ONLY after explicit owner authorization.
2. Publish to PyPI ONLY after explicit owner authorization (`omnicli` verified `HTTP 404` / available on `pypi.org/pypi/omnicli/json` and `pypi.org/simple/omnicli/`).

Non-negotiable constraints:
- Runtime: Python 3.9+ standard library ONLY (zero third-party runtime dependencies; run sandboxed commands using `/Library/Developer/CommandLineTools/usr/bin/python3` and `/Library/Developer/CommandLineTools/usr/bin/git` with `PATH="/Library/Developer/CommandLineTools/usr/bin:$PATH" DEVELOPER_DIR=/Library/Developer/CommandLineTools`).
- Full host test runs (`sandbox-exec` + local HTTP) require unsandboxed execution (`PYTHONPATH=. /Library/Developer/CommandLineTools/usr/bin/python3 -m unittest discover -s tests -p "test_*.py"`).
- Never pass permission-bypass flags (`--dangerously-skip-permissions`, `bypassPermissions`, `--yolo`, `--dangerously-bypass-approvals-and-sandbox`).
- Never weaken security defaults (`verify_sandbox` fails closed) or run tests without isolated `OMNICLI_HOME`.
- Never merge into `main`, force-push, or publish public releases/packages without explicit authorization.
```
