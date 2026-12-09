"""
AI Trio Ensemble synthesizer for OmniCLI.
Consolidates diagnostics and capability outputs from muse, codex, and agy CLIs.
"""

import datetime
import json
import os
import shutil
import sys
from pathlib import Path
from typing import Optional

from omnicli import paths, security


def synthesize(output_dir: Optional[str] = None):
    target_dir = Path(output_dir or os.getcwd()).resolve()
    env_run_dir = os.environ.get("OMNICLI_RUN_DIR", "").strip()
    runs_dir = Path(env_run_dir).expanduser() if env_run_dir else (paths.omni_home() / "runs")

    def read_run(name: str) -> str:
        try:
            f = security.resolve_within(runs_dir, f"{name}.stdout", reject_symlinks=True)
            text, _trunc, _total = security.safe_read_text(f, max_bytes=2_000_000, reject_symlinks=True, allow_missing=True)
            if text:
                return text.strip()
        except Exception:
            pass
        return "(output not found)"

    muse_out = read_run("muse_audit")
    codex_out = read_run("codex_doctor")
    agy_out = read_run("agy_probe")

    # Parse muse skills count
    muse_lines = muse_out.splitlines()
    muse_skill_count = max(0, len(muse_lines) - 1) if muse_lines else 0

    # Parse codex health
    codex_status = "Operational (with warnings)" if "16 ok" in codex_out or "Doctor" in codex_out else "Diagnostics Completed"

    # Parse agy version
    agy_ver = agy_out.strip() or "Installed"

    report_lines = [
        "# AI Trio Ensemble Report",
        f"**Generated:** {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        "**Orchestrator:** OmniCLI",
        "",
        "## Executive Summary",
        "| Agent CLI | Role | Status | Key Metric |",
        "| :--- | :--- | :--- | :--- |",
        f"| **Muse Code** | Terminal Coding Agent | Probed | {muse_skill_count} active skills indexed |",
        f"| **Codex CLI** | Code & Architecture Reviewer | Probed | {codex_status} |",
        f"| **Antigravity (AGY)** | Universal Task Agent | Probed | Engine v{agy_ver} |",
        "",
        "---",
        "",
        "## 1. Muse Code CLI (Skills & Agent Capabilities)",
        "```text",
        "\n".join(muse_lines[:40]),
        f"... ({len(muse_lines)} total lines in log)",
        "```",
        "",
        "## 2. Codex CLI (System Diagnostics & Environment)",
        "```text",
        "\n".join(codex_out.splitlines()[:35]),
        "```",
        "",
        "## 3. Antigravity (AGY) CLI (Engine Verification)",
        "```text",
        f"Antigravity CLI Version: {agy_ver}",
        "```",
        "",
        "---",
        "*Diagnostics only - this recipe does not make the agents work together. Use `omnicli team \"<goal>\"` for that.*",
    ]

    report_content = security.redact_secrets("\n".join(report_lines), redact_paths=False, redact_emails=False)
    security.atomic_write_text(
        target_dir / "AI_TRIO_REPORT.md",
        report_content,
        mode=0o600,
        private_parent=False,
        root=target_dir,
    )

    manifest = {
        "orchestration": {
            "name": "ai-trio-ensemble",
            "managed_by": "omnicli",
            "timestamp": datetime.datetime.now().isoformat(),
            "target_dir": str(target_dir),
        },
        "agents": {
            "muse": {
                "name": "Muse Code",
                "binary": shutil.which("muse") or "not found",
                "active_skills_count": muse_skill_count,
                "status": "ready",
            },
            "codex": {
                "name": "Codex CLI",
                "binary": shutil.which("codex") or "not found",
                "status": "ready",
            },
            "agy": {
                "name": "Antigravity CLI",
                "binary": shutil.which("agy") or "not found",
                "version": agy_ver,
                "status": "ready",
            },
        },
    }

    safe_manifest = security.redact_structure(manifest, redact_paths=False, redact_emails=False)
    security.atomic_write_json(
        target_dir / "agent_ensemble_config.json",
        safe_manifest,
        mode=0o600,
        private_parent=False,
        root=target_dir,
    )
    print(f"✓ AI Trio artifacts generated successfully in {target_dir}")


if __name__ == "__main__":
    out = sys.argv[1] if len(sys.argv) > 1 else None
    synthesize(out)
