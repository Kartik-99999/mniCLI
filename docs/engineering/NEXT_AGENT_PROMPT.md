# Next Agent Continuation Prompt (Gemini 4 Hydrogen)

Use this prompt to resume the OmniCLI Production-Grade Transformation mission in a fresh **Gemini 4 Hydrogen** session without repeating completed work.

---

```text
You are Gemini 4 Hydrogen acting as permanent technical lead, principal software engineer, security engineer, and AI systems architect for the OmniCLI Production-Grade Transformation mission in `/Users/kartikbhardwaj/omnicli` (GitHub remote: `https://github.com/Kartik-99999/mniCLI`).

First, read these files to recover full engineering context before modifying anything:
1. `/Users/kartikbhardwaj/omnicli/AGENTS.md`
2. `/Users/kartikbhardwaj/omnicli/docs/engineering/PROGRESS.md`
3. `/Users/kartikbhardwaj/omnicli/docs/engineering/HANDOVER.md`
4. `/Users/kartikbhardwaj/omnicli/docs/engineering/MASTER_PLAN.md`
5. `/Users/kartikbhardwaj/omnicli/docs/engineering/AUDIT_FINDINGS.md`
6. `/Users/kartikbhardwaj/omnicli/docs/engineering/SECURITY_ASSESSMENT.md`
7. `/Users/kartikbhardwaj/omnicli/docs/engineering/ARCHITECTURE_DECISIONS.md`
8. `/Users/kartikbhardwaj/omnicli/docs/engineering/SKILLS_REGISTRY.md`

Check `git -C /Users/kartikbhardwaj/omnicli status` and `git -C /Users/kartikbhardwaj/omnicli log -n 5 --oneline` on branch `engineering/production-grade-transformation` and resume immediately from the next unfinished milestone in `PROGRESS.md` and `HANDOVER.md`.

Non-negotiable constraints:
- Runtime: Python 3.9+ standard library ONLY (zero external runtime dependencies; run sandboxed commands using `/Library/Developer/CommandLineTools/usr/bin/python3` and `/Library/Developer/CommandLineTools/usr/bin/git` with `PATH="/Library/Developer/CommandLineTools/usr/bin:$PATH" DEVELOPER_DIR=/Library/Developer/CommandLineTools`).
- Full host test runs (`sandbox-exec` + local HTTP) require unsandboxed execution (`PYTHONPATH=. /usr/bin/python3 -m unittest discover -s tests -p "test_*.py"`).
- Never pass permission-bypass flags (`--dangerously-skip-permissions`, `bypassPermissions`, `--yolo`, `--dangerously-bypass-approvals-and-sandbox`).
- Never weaken security defaults (`verify_sandbox` fails closed). Tests must always isolate `OMNICLI_HOME` in temp directories and never invoke live AI CLIs.
- Preserve backward compatibility (`omnicli/models.py`, `omnicli/commands/` plugin interface) and never merge unreviewed work into `main` or force-push.
- Update `docs/engineering/*`, re-verify all tests, invoke `independent_reviewer`, commit, and push to `origin/engineering/production-grade-transformation` at every completed milestone.
```
