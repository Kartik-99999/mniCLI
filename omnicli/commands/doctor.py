"""
`omnicli doctor` - check that OmniCLI is healthy, like Claude Code's /doctor.

    omnicli doctor            offline checks + the cached AI-agent health
    omnicli doctor --check    also pings every installed AI CLI (one tiny prompt each)
    omnicli doctor --fix      apply safe, local fixes (never edits agents.json/config.json,
                              never installs anything)
    omnicli doctor --json     machine-readable output

Every check is a small function returning Check(status, name, detail, hint) objects,
grouped into sections: Install, Environment, Config, AI agents, Runs. A check that can
be repaired safely carries a `fix` callable that --fix runs. The exit code is 1 if any
check FAILs, else 0.
"""

from __future__ import annotations

import json
import shutil
import sys
from typing import Dict, List, Optional

from omnicli import agents as ag
from omnicli.commands._doctor_checks import (
    _AUTH_WORDS,
    _EXPECTED,
    CHECK_NOTICE,
    FAIL,
    FIXED,
    GIT_TIMEOUT,
    INFO,
    LOGIN_HINTS,
    MIN_FREE_BYTES,
    MIN_PYTHON,
    NAME_WIDTH,
    PASS,
    SECTIONS,
    VERSION_TIMEOUT,
    WARN,
    Check,
    FixFn,
    _age,
    _agent_hint,
    _agent_version,
    _atomic_write_json,
    _canonical,
    _capture,
    _checkout_bin,
    _drop_raw_registry_key,
    _first_line,
    _fix_clear_cached_failure,
    _fix_create_home,
    _fix_forget,
    _fix_mark_stopped,
    _git_config,
    _json_error,
    _load_specs,
    _nearest_existing,
    _plural,
    _read_health_cache,
    _setting_problem,
    _tilde,
    _tool_report,
    _versions,
    _which,
    _writable,
    check_agents,
    check_agents_config,
    check_command_on_path,
    check_dev_tools,
    check_disk_space,
    check_git,
    check_git_identity,
    check_home,
    check_package,
    check_python,
    check_runs,
    check_settings,
)
from omnicli.ui import c_bold, c_cyan, c_dim, c_green, c_red, c_yellow

NAMES = ["doctor"]

__all__ = [
    "CHECK_NOTICE", "FAIL", "FIXED", "GIT_TIMEOUT", "INFO", "LOGIN_HINTS",
    "MIN_FREE_BYTES", "MIN_PYTHON", "NAMES", "NAME_WIDTH", "PASS", "SECTIONS",
    "VERSION_TIMEOUT", "WARN", "Check", "FixFn", "_AUTH_WORDS", "_EXPECTED",
    "_age", "_agent_hint", "_agent_version", "_atomic_write_json", "_badge",
    "_canonical", "_capture", "_checkout_bin", "_drop_raw_registry_key",
    "_first_line", "_fix_clear_cached_failure", "_fix_create_home", "_fix_forget",
    "_fix_mark_stopped", "_git_config", "_json_error", "_load_specs",
    "_nearest_existing", "_plural", "_read_health_cache", "_setting_problem",
    "_tilde", "_tool_report", "_versions", "_which", "_writable", "add_parser",
    "ag", "apply_fixes", "check_agents", "check_agents_config",
    "check_command_on_path", "check_dev_tools", "check_disk_space", "check_git",
    "check_git_identity", "check_home", "check_package", "check_python",
    "check_runs", "check_settings", "handler", "render", "run_checks", "shutil",
    "summarize",
]


def run_checks(specs: Optional[Dict[str, Dict]] = None, fresh: Optional[Dict[str, Dict]] = None) -> List[Check]:
    """Run all doctor check sections using facade-level references."""
    specs = _load_specs() if specs is None else specs
    plan = [
        ("Install", [check_python, check_package, check_command_on_path]),
        ("Environment", [check_git, check_git_identity, check_home, check_disk_space, check_dev_tools]),
        ("Config", [check_agents_config, lambda: check_settings(specs)]),
        ("AI agents", [lambda: check_agents(specs, fresh)]),
        ("Runs", [check_runs]),
    ]
    results: List[Check] = []
    for section, fns in plan:
        for fn in fns:
            try:
                res = fn()
            except Exception as ex:  # a doctor bug must never hide the other checks
                res = Check(WARN, getattr(fn, "__name__", "check").replace("check_", ""),
                            f"this check crashed: {type(ex).__name__}: {ex}")
            for c in (res if isinstance(res, list) else [res]):
                c.section = section
                results.append(c)
    return results


def apply_fixes(results: List[Check]) -> List[Dict]:
    """Execute attached safe fix functions for reported checks."""
    applied = []
    for c in results:
        if c.fix is None:
            continue
        try:
            resolved, msg = c.fix()
            ok = True
        except Exception as ex:
            resolved, ok, msg = False, False, f"could not fix {c.name}: {ex}"
        if resolved:
            c.status = FIXED
        c.fix_message = msg
        c.fix_ok = ok
        applied.append({"section": c.section, "name": c.name, "ok": ok, "resolved": resolved, "message": msg})
    return applied


def summarize(results: List[Check]) -> Dict:
    """Count passed, warned, failed, fixed, and info checks."""
    count = lambda s: sum(1 for c in results if c.status == s)  # noqa: E731
    return {"passed": count(PASS), "warnings": count(WARN), "failures": count(FAIL),
            "fixed": count(FIXED), "info": count(INFO)}


def _badge(status: str) -> str:
    color = {PASS: c_green, WARN: c_yellow, FAIL: c_red, FIXED: c_cyan}.get(status, c_dim)
    return color(f"{status:<5}")


def render(results: List[Check], fixes: List[Dict], summary: Dict, did_fix: bool, did_check: bool) -> None:
    """Print human-readable diagnostic output."""
    width = min(max((len(c.name) for c in results), default=10), NAME_WIDTH)
    indent = " " * (2 + 5 + 2 + width + 2)
    print(f"\n{c_bold(c_cyan('OmniCLI doctor'))}  {c_dim('install · environment · config · AI agents · runs')}")
    for section in SECTIONS:
        rows = [c for c in results if c.section == section]
        if not rows:
            continue
        print(f"\n{c_bold(section)}")
        for c in rows:
            name = c.name if len(c.name) <= width else c.name[: width - 1] + "…"
            print(f"  {_badge(c.status)}  {name:<{width}}  {c.detail}")
            if c.fix_message:
                mark = c_green("✓") if c.fix_ok else c_red("✗")
                print(f"{indent}{mark} {c.fix_message}")
            if c.hint and c.status in (WARN, FAIL, INFO):
                print(indent + c_dim("↳ " + c.hint))

    parts = [
        c_green(f"{summary['passed']} passed"),
        (c_yellow if summary["warnings"] else c_dim)(_plural(summary["warnings"], "warning")),
        (c_red if summary["failures"] else c_dim)(_plural(summary["failures"], "failure")),
    ]
    if summary["fixed"]:
        parts.append(c_cyan(f"{summary['fixed']} fixed"))
    print("\n" + " · ".join(parts))
    if did_fix:
        ok = sum(1 for f in fixes if f["ok"])
        print(c_dim(f"--fix applied {ok} of {len(fixes)} safe local fix{'' if len(fixes) == 1 else 'es'}."
                    if fixes else "--fix: nothing could be fixed automatically."))

    pending = sum(1 for c in results if c.fix is not None and c.status != FIXED)
    if not did_fix and pending:
        print(c_dim(f"Run `omnicli doctor --fix` to apply {pending} safe local fix{'' if pending == 1 else 'es'}."))
    agent_rows = [c for c in results if c.section == "AI agents" and c.name not in ("ready agents", "health cache")]
    if not did_check and any(c.status == WARN or "not checked" in c.detail for c in agent_rows):
        print(c_dim("Run `omnicli doctor --check` to re-test AI CLI logins "
                    "(sends one tiny prompt to each installed AI CLI)."))
    print()


def handler(args) -> int:
    """CLI handler for `omnicli doctor`."""
    as_json = bool(getattr(args, "json", False))
    do_check = bool(getattr(args, "check", False))
    do_fix = bool(getattr(args, "fix", False))

    specs = _load_specs()
    fresh = None
    if do_check:
        print(CHECK_NOTICE, file=sys.stderr if as_json else sys.stdout, flush=True)
        try:
            fresh = ag.check_health(specs, force=True)
        except Exception as ex:
            print(f"[omnicli] the fresh health check failed ({ex}); showing cached health instead",
                  file=sys.stderr)
            fresh = None

    results = run_checks(specs, fresh)
    fixes = apply_fixes(results) if do_fix else []
    summary = summarize(results)
    code = 1 if summary["failures"] else 0

    if as_json:
        print(json.dumps({
            "checks": [c.to_dict() for c in results],
            "fixes": fixes,
            "summary": dict(summary, fresh_check=do_check, exit_code=code),
        }, indent=2))
    else:
        render(results, fixes, summary, do_fix, do_check)
    return code


def add_parser(subparsers) -> None:
    """Register the `doctor` CLI subparser."""
    p = subparsers.add_parser(
        "doctor",
        help="Check OmniCLI's install, environment, config, AI agents and runs (like Claude Code's /doctor)",
        description="Check that OmniCLI is healthy: install, environment, config files, AI agents and saved runs. "
                    "Offline by default - AI agent health comes from the cache unless you pass --check.",
    )
    p.add_argument("--check", action="store_true",
                   help="Also ping every installed AI CLI for a fresh login check. This sends one tiny prompt "
                        "(\"reply PONG\") to each installed AI CLI and uses a little of its quota")
    p.add_argument("--fix", action="store_true",
                   help="Apply safe, local fixes: create the OmniCLI home folder, drop registry entries for "
                        "deleted runs, mark interrupted runs as stopped, clear cached agent failures. Never "
                        "edits agents.json/config.json and never installs anything")
    p.add_argument("--json", action="store_true", help="Print the checks and a summary as JSON")
    p.set_defaults(func=handler)
