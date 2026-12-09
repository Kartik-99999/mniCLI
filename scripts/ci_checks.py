#!/usr/bin/env python3
"""Static, security, Python 3.9+ compatibility, workflow, and release-artifact checks for OmniCLI CI."""

from __future__ import annotations

import argparse
import ast
import json
import math
from pathlib import Path
import py_compile
import re
import sys
import sysconfig
import tarfile
from typing import Dict, List, Optional, Sequence, Set, Tuple
import zipfile

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

OFFICE_ASSETS = (
    "omnicli/commands/office_assets/base.js",
    "omnicli/commands/office_assets/office.css",
    "omnicli/commands/office_assets/scene_office.js",
    "omnicli/commands/office_assets/scene_cricket.js",
)

BENCH_RUNTIME_KEYS = (
    "redact_plain_1mb_ms",
    "redact_secret_1mb_ms",
    "sanitize_terminal_1mb_ms",
    "ledger_rankings_5k_10k_ms",
    "ledger_score_candidates_5k_10k_ms",
    "ledger_peak_kb",
    "dag_validate_200_ms",
    "dag_run_parallel_200_ms",
    "status_snapshot_50_tasks_ms",
    "collect_logs_150_files_ms",
)

PY310_PLUS_TYPING_NAMES = frozenset({
    "Concatenate",
    "LiteralString",
    "Never",
    "NotRequired",
    "ParamSpec",
    "Required",
    "Self",
    "TypeAlias",
    "TypeGuard",
    "TypeVarTuple",
    "Unpack",
    "assert_never",
    "assert_type",
    "dataclass_transform",
    "override",
    "reveal_type",
})

REMOVED_UNITTEST_METHODS = frozenset({
    "assertAlmostEquals",
    "assertEquals",
    "assertNotAlmostEquals",
    "assertNotEquals",
    "assertRaisesRegexp",
    "assertRegexpMatches",
    "assert_",
    "failIf",
    "failUnless",
})

# Explicit audited allowlist for user-invoked shell=True sites (max 1 call each).
ALLOWED_SHELL_TRUE = {
    "omnicli/commands/chat.py": 1,     # interactive `!command` shell escape
    "omnicli/commands/visual.py": 1,   # explicit `--start-command` dev server launcher
}

SECRET_PATTERNS: Tuple[Tuple[str, re.Pattern], ...] = (
    ("private_key_header", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA |ENCRYPTED )?PRIVATE KEY-----")),
    ("aws_access_key", re.compile(r"\b(?:AKIA|ASIA|AROA|AIDA)[0-9A-Z]{16}\b")),
    ("github_token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,})\b")),
    ("api_secret_sk", re.compile(r"\b(?:sk-(?:proj-|ant-|svcacct-|admin-)?[A-Za-z0-9._-]{20,}|(?:sk|rk|pk)_live_[A-Za-z0-9]{12,})\b")),
    ("slack_or_google_or_hf_key", re.compile(r"\b(?:xox[abprs]-[A-Za-z0-9-]{10,}|AIza[0-9A-Za-z_-]{25,}|pypi-AgEI[A-Za-z0-9_-]{20,}|hf_[A-Za-z0-9]{20,})\b")),
    ("webhook_url", re.compile(r"https://(?:hooks\.slack\.com/services/[A-Za-z0-9/_-]{12,}|discord(?:app)?\.com/api/webhooks/[0-9]+/[A-Za-z0-9_-]{12,})")),
    ("url_credentials", re.compile(r"https?://[^/\s:@]+:[^/\s@]+@")),
)

# Known synthetic test vectors inside tests/ only (never permitted in production/CI files).
TEST_SECRET_FIXTURE_MARKERS = (
    "secret_val",
    "hunter2",
    "S3cr3tPass",
    "MIIEowIBAAK",
    "BEGIN RSA PRIVATE KEY-----\\nabc",
    "test-webhook",
)

SHA_USES_RE = re.compile(r"^([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_./-]+)?)@([0-9a-f]{40})$")


def _stdlib_modules() -> Set[str]:
    names = set(getattr(sys, "stdlib_module_names", ()))
    if names:
        return names | {"__future__"}
    found = set(sys.builtin_module_names) | {"__future__", "antigravity", "this"}
    paths = sysconfig.get_paths()
    for key in ("stdlib", "platstdlib"):
        raw_dir = paths.get(key)
        if not raw_dir:
            continue
        base = Path(raw_dir)
        if not base.is_dir():
            continue
        for entry in base.iterdir():
            if entry.name in ("site-packages", "dist-packages", "__pycache__"):
                continue
            if entry.is_file() and entry.suffix == ".py":
                found.add(entry.stem)
            elif entry.is_dir() and (entry.name == "lib-dynload" or (entry / "__init__.py").is_file()):
                if entry.name == "lib-dynload":
                    for ext in entry.iterdir():
                        if ext.is_file():
                            found.add(ext.name.split(".", 1)[0])
                else:
                    found.add(entry.name)
    return found


def _catches_import_error(handlers: Sequence[ast.ExceptHandler]) -> bool:
    for h in handlers:
        if h.type is None:
            return True
        if isinstance(h.type, ast.Name) and h.type.id in ("ImportError", "ModuleNotFoundError", "Exception", "BaseException"):
            return True
        if isinstance(h.type, ast.Tuple):
            for elt in h.type.elts:
                if isinstance(elt, ast.Name) and elt.id in ("ImportError", "ModuleNotFoundError", "Exception", "BaseException"):
                    return True
    return False


def _contains_bitor(node: Optional[ast.AST]) -> bool:
    if node is None:
        return False
    return any(isinstance(sub, ast.BinOp) and isinstance(sub.op, ast.BitOr) for sub in ast.walk(node))


class _PyAuditVisitor(ast.NodeVisitor):
    def __init__(self, rel: str, source: str, stdlib: Set[str], has_future_annotations: bool) -> None:
        self.rel = rel
        self.source = source
        self.stdlib = stdlib
        self.has_future_annotations = has_future_annotations
        self.try_import_depth = 0
        self.errors: List[str] = []
        self.shell_true_lines: List[int] = []

    def _err(self, lineno: int, msg: str) -> None:
        self.errors.append(f"{self.rel}:{lineno}: {msg}")

    def visit_Try(self, node: ast.Try) -> None:
        guarded = _catches_import_error(node.handlers)
        if guarded:
            self.try_import_depth += 1
        try:
            for stmt in node.body:
                self.visit(stmt)
        finally:
            if guarded:
                self.try_import_depth -= 1
        for h in node.handlers:
            self.visit(h)
        for stmt in node.orelse:
            self.visit(stmt)
        for stmt in node.finalbody:
            self.visit(stmt)

    def generic_visit(self, node: ast.AST) -> None:
        cls_name = type(node).__name__
        if cls_name in ("Match", "TryStar", "TypeAlias"):
            self._err(getattr(node, "lineno", 1), f"Python >3.9 syntax construct '{cls_name}' is disallowed")
        if getattr(node, "type_params", None):
            self._err(getattr(node, "lineno", 1), "Python 3.12+ PEP 695 type_params syntax is disallowed")
        super().generic_visit(node)

    def _check_import_root(self, lineno: int, top_mod: str, full_name: str) -> None:
        if top_mod == "omnicli":
            return
        if self.rel.startswith("tests/") and top_mod in ("scripts", "fake_agent"):
            return
        if self.rel.startswith("scripts/") and top_mod == "scripts":
            return
        if top_mod == "tomllib":
            if self.try_import_depth == 0:
                self._err(lineno, "unguarded 'import tomllib' requires Python 3.11+")
            return
        if top_mod == "tomli":
            if self.rel == "omnicli/cli.py" and self.try_import_depth > 0:
                return
            self._err(lineno, "unguarded or non-allowlisted 'tomli' import breaks zero-dependency guarantee")
            return
        if top_mod == "setuptools" and self.rel == "setup.py":
            return
        if top_mod not in self.stdlib:
            self._err(lineno, f"non-stdlib import '{full_name}' breaks zero runtime dependency requirement")

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            top = alias.name.split(".", 1)[0]
            self._check_import_root(node.lineno, top, alias.name)
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.level == 0 and node.module:
            top = node.module.split(".", 1)[0]
            self._check_import_root(node.lineno, top, node.module)
            if node.module == "typing" and self.try_import_depth == 0:
                bad = [a.name for a in node.names if a.name in PY310_PLUS_TYPING_NAMES]
                if bad:
                    self._err(node.lineno, f"Python >3.9 typing symbol(s) {bad} imported unguarded")
            if node.module == "itertools" and self.try_import_depth == 0:
                if any(a.name == "pairwise" for a in node.names):
                    self._err(node.lineno, "itertools.pairwise requires Python 3.10+")
            if node.module == "datetime" and self.try_import_depth == 0:
                if any(a.name == "UTC" for a in node.names):
                    self._err(node.lineno, "datetime.UTC requires Python 3.11+ (use datetime.timezone.utc)")
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if node.attr == "UTC" and isinstance(node.value, ast.Name) and node.value.id in ("datetime", "dt"):
            self._err(node.lineno, "datetime.UTC requires Python 3.11+ (use datetime.timezone.utc)")
        self.generic_visit(node)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        if not self.has_future_annotations:
            all_args = list(node.args.posonlyargs) + list(node.args.args) + list(node.args.kwonlyargs)
            if node.args.vararg:
                all_args.append(node.args.vararg)
            if node.args.kwarg:
                all_args.append(node.args.kwarg)
            for arg in all_args:
                if _contains_bitor(arg.annotation):
                    self._err(arg.lineno, "PEP 604 `X | Y` annotation without `from __future__ import annotations` fails on Python 3.9")
            if _contains_bitor(node.returns):
                self._err(node.lineno, "PEP 604 `X | Y` return annotation without `from __future__ import annotations` fails on Python 3.9")
        self.generic_visit(node)

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if not self.has_future_annotations and _contains_bitor(node.annotation):
            self._err(node.lineno, "PEP 604 `X | Y` variable annotation without `from __future__ import annotations` fails on Python 3.9")
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        if isinstance(node.func, ast.Name) and node.func.id in ("isinstance", "issubclass"):
            for arg in node.args[1:]:
                if _contains_bitor(arg):
                    self._err(node.lineno, f"{node.func.id}(..., A | B) requires Python 3.10+ (use a tuple)")
        if isinstance(node.func, ast.Name) and node.func.id == "zip":
            if any(kw.arg == "strict" for kw in node.keywords):
                self._err(node.lineno, "zip(..., strict=...) requires Python 3.10+")
        if (isinstance(node.func, ast.Name) and node.func.id == "dataclass") or (
            isinstance(node.func, ast.Attribute) and node.func.attr == "dataclass"
        ):
            bad_kw = [kw.arg for kw in node.keywords if kw.arg in ("slots", "kw_only", "match_args")]
            if bad_kw:
                self._err(node.lineno, f"@dataclass({', '.join(bad_kw)}=...) requires Python 3.10+")
        if self.rel.startswith("tests/") and isinstance(node.func, ast.Attribute):
            if node.func.attr in REMOVED_UNITTEST_METHODS:
                self._err(node.lineno, f"unittest method '{node.func.attr}' was removed in Python 3.12")
        for kw in node.keywords:
            if kw.arg == "shell" and isinstance(kw.value, ast.Constant) and bool(kw.value.value):
                self.shell_true_lines.append(node.lineno)
        self.generic_visit(node)


def _has_future_annotations(tree: ast.Module) -> bool:
    for stmt in tree.body:
        if isinstance(stmt, ast.ImportFrom) and stmt.module == "__future__":
            if any(a.name == "annotations" for a in stmt.names):
                return True
    return False


def check_python_sources(repo_root: Path = REPO_ROOT) -> List[str]:
    errors: List[str] = []
    stdlib = _stdlib_modules()
    targets: List[Path] = []
    for folder in ("omnicli", "tests", "scripts"):
        root = repo_root / folder
        if root.is_dir():
            targets.extend(sorted(p for p in root.rglob("*.py") if "__pycache__" not in p.parts))
    bin_cli = repo_root / "bin" / "omnicli"
    if bin_cli.is_file():
        targets.append(bin_cli)
    setup_py = repo_root / "setup.py"
    if setup_py.is_file():
        targets.append(setup_py)

    for path in targets:
        rel = path.relative_to(repo_root).as_posix()
        try:
            py_compile.compile(str(path), doraise=True)
        except py_compile.PyCompileError as ex:
            errors.append(f"{rel}: compile error: {ex.msg}")
            continue
        source = path.read_text(encoding="utf-8")
        try:
            tree = ast.parse(source, filename=str(path))
        except SyntaxError as ex:
            errors.append(f"{rel}:{ex.lineno}: syntax error: {ex.msg}")
            continue
        visitor = _PyAuditVisitor(rel, source, stdlib, _has_future_annotations(tree))
        visitor.visit(tree)
        errors.extend(visitor.errors)

        if not rel.startswith("tests/"):
            expected_count = ALLOWED_SHELL_TRUE.get(rel, 0)
            if len(visitor.shell_true_lines) > expected_count:
                errors.append(
                    f"{rel}: unexpected shell=True call(s) at lines {visitor.shell_true_lines} "
                    f"(allowed count={expected_count})"
                )
    return errors


def check_pyproject_and_deps(repo_root: Path = REPO_ROOT) -> List[str]:
    errors: List[str] = []
    pyproject = repo_root / "pyproject.toml"
    if not pyproject.is_file():
        return ["missing pyproject.toml"]

    for forbidden_dep_file in ("requirements.txt", "requirements-dev.txt", "Pipfile", "Pipfile.lock", "poetry.lock", "setup.cfg"):
        if (repo_root / forbidden_dep_file).exists():
            errors.append(f"unexpected dependency/legacy metadata file present: {forbidden_dep_file}")

    from omnicli import __version__, cli
    data = cli._load_toml(pyproject.read_text(encoding="utf-8"))

    build_sys = data.get("build-system") or {}
    if build_sys.get("build-backend") != "setuptools.build_meta":
        errors.append("pyproject.toml [build-system].build-backend must be 'setuptools.build_meta'")
    reqs = build_sys.get("requires") or []
    if not any(isinstance(r, str) and r.startswith("setuptools>=") for r in reqs):
        errors.append("pyproject.toml [build-system].requires must declare setuptools>=61.0")

    proj = data.get("project") or {}
    if proj.get("name") != "omnicli":
        errors.append(f"pyproject.toml [project].name must be 'omnicli', got {proj.get('name')!r}")
    if proj.get("version") != __version__:
        errors.append(f"version mismatch: pyproject.toml={proj.get('version')!r} vs omnicli.__version__={__version__!r}")
    if not str(proj.get("requires-python") or "").startswith(">=3.9"):
        errors.append(f"pyproject.toml requires-python must start with '>=3.9', got {proj.get('requires-python')!r}")
    if proj.get("dependencies"):
        errors.append(f"pyproject.toml must have zero runtime dependencies, got {proj.get('dependencies')!r}")
    if proj.get("optional-dependencies"):
        errors.append(f"pyproject.toml must not define optional-dependencies, got {proj.get('optional-dependencies')!r}")

    scripts = proj.get("scripts") or {}
    if scripts.get("omnicli") != "omnicli.cli:main" or scripts.get("cliconnect") != "omnicli.cli:main":
        errors.append(f"pyproject.toml [project.scripts] invalid: {scripts!r}")

    pkg_data = ((data.get("tool") or {}).get("setuptools") or {}).get("package-data") or {}
    if pkg_data.get("omnicli.commands") != ["office_assets/*"]:
        errors.append(f"pyproject.toml package-data for omnicli.commands must be ['office_assets/*'], got {pkg_data!r}")

    for asset in OFFICE_ASSETS:
        if not (repo_root / asset).is_file():
            errors.append(f"missing required office asset: {asset}")
    return errors


def check_forbidden_flags_and_secrets(repo_root: Path = REPO_ROOT) -> List[str]:
    errors: List[str] = []
    from omnicli import agents, security

    flag_fields = ("readonly", "edit", "base_args", "args", "model_args", "effort_args", "add_dir_args", "image_args")
    for name, spec in agents.BUILTIN_AGENTS.items():
        for field_name in flag_fields:
            vals = spec.get(field_name) or []
            blob = " ".join(str(x) for x in vals).lower()
            for bad in security.DANGEROUS_ADAPTER_FLAGS:
                if bad in blob:
                    errors.append(f"BUILTIN_AGENTS[{name!r}][{field_name!r}] contains forbidden flag {bad!r}")

    for rel_root in ("omnicli/agents.py", "omnicli/commands"):
        target = repo_root / rel_root
        files = [target] if target.is_file() else sorted(target.rglob("*.py")) if target.is_dir() else []
        for p in files:
            if "__pycache__" in p.parts:
                continue
            rel = p.relative_to(repo_root).as_posix()
            tree = ast.parse(p.read_text(encoding="utf-8"), filename=str(p))
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    low = node.value.lower()
                    for bad in security.DANGEROUS_ADAPTER_FLAGS:
                        if bad in low:
                            errors.append(f"{rel}:{node.lineno}: forbidden adapter flag literal {bad!r}")

    scan_roots = ["omnicli", "bin", "scripts", ".github", "tests", "docs"]
    scan_files: List[Path] = []
    for root_name in scan_roots:
        p = repo_root / root_name
        if p.is_dir():
            scan_files.extend(
                sorted(f for f in p.rglob("*") if f.is_file() and "__pycache__" not in f.parts and not f.name.endswith(".pyc"))
            )
    for single in ("pyproject.toml", "setup.py", "README.md", "SECURITY.md", "CONTRIBUTING.md", "CHANGELOG.md"):
        sp = repo_root / single
        if sp.is_file():
            scan_files.append(sp)

    for fpath in scan_files:
        rel = fpath.relative_to(repo_root).as_posix()
        try:
            text = fpath.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        is_test = rel.startswith("tests/")
        for lineno, line in enumerate(text.splitlines(), start=1):
            for label, pat in SECRET_PATTERNS:
                if pat.search(line):
                    if is_test and any(marker in line for marker in TEST_SECRET_FIXTURE_MARKERS):
                        continue
                    errors.append(f"{rel}:{lineno}: potential hardcoded secret ({label})")
    return errors


def _strip_yaml_comment(line: str) -> str:
    """Remove unquoted YAML `# ...` trailing comments cleanly."""
    q = ""
    esc = False
    for idx, ch in enumerate(line):
        if esc:
            esc = False
            continue
        if q == '"' and ch == "\\":
            esc = True
            continue
        if q:
            if ch == q:
                q = ""
            continue
        if ch in ('"', "'"):
            q = ch
        elif ch == "#" and (idx == 0 or line[idx - 1].isspace()):
            return line[:idx]
    return line


def _leading_spaces(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def check_workflow_file(wf: Path, repo_root: Path = REPO_ROOT) -> List[str]:
    errors: List[str] = []
    try:
        rel = wf.relative_to(repo_root).as_posix()
    except ValueError:
        rel = str(wf)
    raw_lines = wf.read_text(encoding="utf-8").splitlines()
    if any("\t" in ln for ln in raw_lines):
        errors.append(f"{rel}: tabs are disallowed in YAML workflows")

    has_top_empty_perms = False
    has_concurrency = False
    has_cancel_in_progress = False
    in_on = False
    in_concurrency = False
    in_jobs = False
    current_job: Optional[str] = None
    job_info: Dict[str, Dict[str, bool]] = {}
    in_job_perms = False

    in_run_block = False
    run_block_col = -1

    in_checkout_with = False
    checkout_col = -1
    checkout_has_persist_false = False
    checkout_start_line = 0

    for idx, raw in enumerate(raw_lines, start=1):
        stripped = raw.strip()
        indent = _leading_spaces(raw)

        if in_run_block:
            if not stripped:
                continue
            if indent > run_block_col:
                if "${{" in raw:
                    errors.append(f"{rel}:{idx}: disallowed '${{{{ ... }}}}' expression inside run block")
                continue
            in_run_block = False
            run_block_col = -1

        code = _strip_yaml_comment(stripped).strip()
        if not code:
            continue

        if in_checkout_with and (indent <= checkout_col or code.startswith("- ")):
            if not checkout_has_persist_false:
                errors.append(f"{rel}:{checkout_start_line}: actions/checkout missing 'persist-credentials: false'")
            in_checkout_with = False

        if indent == 0:
            in_on = code == "on:" or code.startswith("on:")
            in_concurrency = code == "concurrency:"
            in_jobs = code == "jobs:"
            in_job_perms = False
            current_job = None
            if in_on and re.search(r"\bpull_request_target\b", code):
                errors.append(f"{rel}:{idx}: 'pull_request_target' trigger is forbidden")
            if code == "permissions: {}":
                has_top_empty_perms = True
            elif code.startswith("permissions:"):
                errors.append(f"{rel}:{idx}: top-level permissions must be '{{}}' (got {code!r})")
            continue

        if in_on and re.search(r"\bpull_request_target\b", code):
            errors.append(f"{rel}:{idx}: 'pull_request_target' trigger is forbidden")

        if in_concurrency and indent >= 2:
            has_concurrency = True
            if re.match(r"^cancel-in-progress:\s*true$", code):
                has_cancel_in_progress = True

        if in_jobs:
            if indent == 2 and code.endswith(":"):
                current_job = code[:-1]
                job_info[current_job] = {"contents_read": False, "timeout": False}
                in_job_perms = False
                continue

            if current_job is not None:
                if indent == 4:
                    in_job_perms = code == "permissions:"
                    if code.startswith("permissions:") and code != "permissions:":
                        errors.append(f"{rel}:{idx}: job {current_job!r} must scope permissions explicitly per line")
                    if re.match(r"^timeout-minutes:\s*\d+", code):
                        job_info[current_job]["timeout"] = True
                elif in_job_perms and indent >= 6:
                    perm_m = re.match(r"^([A-Za-z0-9_-]+)\s*:\s*(.+)$", code)
                    if not perm_m:
                        errors.append(f"{rel}:{idx}: unexpected permissions syntax {code!r} in job {current_job!r}")
                    else:
                        scope, level = perm_m.group(1), perm_m.group(2).strip()
                        if scope == "contents" and level == "read":
                            job_info[current_job]["contents_read"] = True
                        elif level != "read":
                            errors.append(f"{rel}:{idx}: overly broad permission {code!r} in job {current_job!r}")

            uses_m = re.match(r"^(?:-\s+)?uses:\s*(.+)$", code)
            if uses_m:
                ref_raw = uses_m.group(1).strip().strip("'\"")
                m_sha = SHA_USES_RE.match(ref_raw)
                if not m_sha:
                    errors.append(f"{rel}:{idx}: action {ref_raw!r} must be pinned to a full 40-char commit SHA")
                elif m_sha.group(1) == "actions/checkout":
                    in_checkout_with = True
                    checkout_col = indent if code.startswith("- ") else max(0, indent - 2)
                    checkout_has_persist_false = False
                    checkout_start_line = idx
                continue

            if in_checkout_with and indent > checkout_col:
                if re.match(r"^persist-credentials:\s*false$", code):
                    checkout_has_persist_false = True

            run_m = re.match(r"^(?:-\s+)?run:\s*(.*)$", stripped)
            if run_m:
                raw_body = run_m.group(1).strip()
                header_body = _strip_yaml_comment(raw_body).strip()
                key_col = indent + (2 if stripped.startswith("- ") else 0)
                if re.match(r"^[|>](?:[+-]?\d+|\d+[+-]?|[+-])?$", header_body):
                    in_run_block = True
                    run_block_col = key_col
                elif "${{" in raw_body:
                    errors.append(f"{rel}:{idx}: disallowed '${{{{ ... }}}}' expression inside inline run")

    if in_checkout_with and not checkout_has_persist_false:
        errors.append(f"{rel}:{checkout_start_line}: actions/checkout missing 'persist-credentials: false'")
    if not has_top_empty_perms:
        errors.append(f"{rel}: missing top-level 'permissions: {{}}'")
    if not (has_concurrency and has_cancel_in_progress):
        errors.append(f"{rel}: missing concurrency block with 'cancel-in-progress: true'")
    if not job_info:
        errors.append(f"{rel}: no jobs found")
    for jname, jmeta in job_info.items():
        if not jmeta["contents_read"]:
            errors.append(f"{rel}: job {jname!r} missing 'permissions: contents: read'")
        if not jmeta["timeout"]:
            errors.append(f"{rel}: job {jname!r} missing 'timeout-minutes'")

    return errors


def check_workflows(repo_root: Path = REPO_ROOT) -> List[str]:
    wf_dir = repo_root / ".github" / "workflows"
    if not wf_dir.is_dir():
        return ["missing .github/workflows directory"]
    wf_files = sorted(list(wf_dir.glob("*.yml")) + list(wf_dir.glob("*.yaml")))
    if not wf_files:
        return ["no workflow YAML files found in .github/workflows"]
    errors: List[str] = []
    for wf in wf_files:
        errors.extend(check_workflow_file(wf, repo_root=repo_root))
    return errors


def check_coverage_file(cov_path: Path, min_critical: float) -> List[str]:
    from scripts.measure_coverage import CRITICAL_MODULES

    data = json.loads(cov_path.read_text(encoding="utf-8"))
    errors: List[str] = []
    if not data.get("tests_ok"):
        errors.append(f"coverage run failed: failures={data.get('failures')} errors={data.get('errors')}")
    if int(data.get("tests_run") or 0) <= 0:
        errors.append("coverage run executed zero tests")
    crit = float(data.get("critical_pct") or 0.0)
    if crit < min_critical:
        errors.append(f"critical_pct {crit:.1f}% < threshold {min_critical:.1f}%")
    seen = {m["module"]: m for m in data.get("modules", [])}
    for req_mod in CRITICAL_MODULES:
        mod_entry = seen.get(req_mod)
        if mod_entry is None:
            errors.append(f"critical module missing from coverage report: {req_mod}")
        elif int(mod_entry.get("exec_lines") or 0) <= 0 or float(mod_entry.get("pct") or 0.0) <= 0.0:
            errors.append(f"critical module has zero coverage: {req_mod}")
    return errors


def check_dist_dir(dist_dir: Path, site_packages: Optional[Path] = None) -> List[str]:
    errors: List[str] = []
    from omnicli import __version__

    wheels = sorted(dist_dir.glob("*.whl"))
    sdists = sorted(dist_dir.glob("*.tar.gz"))
    if len(wheels) != 1:
        errors.append(f"expected exactly 1 wheel in {dist_dir}, found {len(wheels)}: {[w.name for w in wheels]}")
    if len(sdists) != 1:
        errors.append(f"expected exactly 1 sdist (.tar.gz) in {dist_dir}, found {len(sdists)}: {[s.name for s in sdists]}")
    if errors:
        return errors

    whl_path = wheels[0]
    with zipfile.ZipFile(whl_path) as zf:
        names = set(zf.namelist())
        for asset in OFFICE_ASSETS:
            if asset not in names:
                errors.append(f"wheel {whl_path.name} missing package-data asset {asset}")
        bad_wheel = sorted(n for n in names if n.startswith(("tests/", "scripts/", ".github/", ".omnicli/")) or "/tests/" in n)
        if bad_wheel:
            errors.append(f"wheel {whl_path.name} contains forbidden files: {bad_wheel[:8]}")
        meta_files = [n for n in names if n.endswith(".dist-info/METADATA")]
        ep_files = [n for n in names if n.endswith(".dist-info/entry_points.txt")]
        if not meta_files or not ep_files:
            errors.append(f"wheel {whl_path.name} missing .dist-info/METADATA or entry_points.txt")
        else:
            meta_txt = zf.read(meta_files[0]).decode("utf-8")
            if not re.search(r"^Name:\s*omnicli$", meta_txt, re.MULTILINE) or not re.search(
                rf"^Version:\s*{re.escape(__version__)}$", meta_txt, re.MULTILINE
            ):
                errors.append(f"wheel METADATA missing expected Name/Version ({__version__})")
            if "Requires-Dist:" in meta_txt:
                errors.append("wheel METADATA unexpectedly declares Requires-Dist dependencies")
            ep_txt = zf.read(ep_files[0]).decode("utf-8")
            for script_line in ("omnicli = omnicli.cli:main", "cliconnect = omnicli.cli:main"):
                if script_line not in ep_txt:
                    errors.append(f"wheel entry_points.txt missing '{script_line}'")

    sdist_path = sdists[0]
    with tarfile.open(sdist_path, "r:gz") as tf:
        raw_names = [m.name for m in tf.getmembers()]
    norm_names: Set[str] = set()
    for raw in raw_names:
        parts = Path(raw).parts
        if len(parts) > 1:
            norm_names.add(Path(*parts[1:]).as_posix())
    for req in ("pyproject.toml", "README.md", "omnicli/__init__.py", *OFFICE_ASSETS):
        if req not in norm_names:
            errors.append(f"sdist {sdist_path.name} missing required file {req}")
    bad_sdist = sorted(
        n for n in norm_names
        if n.startswith((".omnicli/", ".venv/", "dist/", "build/", ".git/"))
        or "__pycache__/" in n
        or n.endswith((".pyc", ".DS_Store"))
    )
    if bad_sdist:
        errors.append(f"sdist {sdist_path.name} contains forbidden artifacts: {bad_sdist[:8]}")

    if site_packages is not None:
        for asset in OFFICE_ASSETS:
            if not (site_packages / asset).is_file():
                errors.append(f"installed site-packages missing {asset}")
        if (site_packages / "tests").exists():
            errors.append("installed site-packages unexpectedly contains 'tests/'")
    return errors


def check_bench_file(bench_path: Path, expected_runs: int) -> List[str]:
    errors: List[str] = []
    data = json.loads(bench_path.read_text(encoding="utf-8"))
    cold = data.get("cli_cold_start") or {}
    if int(cold.get("runs") or 0) != expected_runs:
        errors.append(f"benchmark cli_cold_start.runs={cold.get('runs')!r}, expected {expected_runs}")
    for k in ("median_ms", "min_ms", "max_ms"):
        val = cold.get(k)
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val) or val <= 0:
            errors.append(f"benchmark cli_cold_start.{k} invalid: {val!r}")
    rt = data.get("runtime") or {}
    for k in BENCH_RUNTIME_KEYS:
        val = rt.get(k)
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val) or val < 0:
            errors.append(f"benchmark runtime.{k} invalid: {val!r}")
    return errors


def main() -> int:
    parser = argparse.ArgumentParser(description="OmniCLI CI static, security, workflow, and artifact checks")
    parser.add_argument("--check-coverage", type=Path, help="Validate JSON output from scripts/measure_coverage.py")
    parser.add_argument("--min-critical", type=float, default=85.0, help="Minimum critical module coverage %%")
    parser.add_argument("--check-dist", type=Path, help="Validate built wheel and sdist inside dist directory")
    parser.add_argument("--site-packages", type=Path, help="Optional isolated venv site-packages path to verify install")
    parser.add_argument("--check-bench", type=Path, help="Validate JSON output from scripts/benchmark.py")
    parser.add_argument("--expected-runs", type=int, default=3, help="Expected CLI benchmark sample runs")
    args = parser.parse_args()

    errors: List[str] = []
    if args.check_coverage:
        errors.extend(check_coverage_file(args.check_coverage, args.min_critical))
    elif args.check_dist:
        errors.extend(check_dist_dir(args.check_dist, args.site_packages))
    elif args.check_bench:
        errors.extend(check_bench_file(args.check_bench, args.expected_runs))
    else:
        errors.extend(check_python_sources())
        errors.extend(check_pyproject_and_deps())
        errors.extend(check_forbidden_flags_and_secrets())
        errors.extend(check_workflows())

    if errors:
        for err in errors:
            print(f"[FAIL] {err}", file=sys.stderr)
        return 1
    print("[PASS] OmniCLI CI checks passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
