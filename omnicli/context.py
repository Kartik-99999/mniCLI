"""
Execution context and variable interpolation engine for OmniCLI.
Passes data, stdout, exit codes, and environment variables across ordered CLI steps.
"""

import json
import os
from pathlib import Path
import re
import shlex
import threading
from typing import Any, Dict, List, Optional, Tuple

from omnicli import dag, security
from omnicli.models import StepResult

_TPL_RE = re.compile(r"\{prev\}|\{\{\s*([a-zA-Z0-9_.\-\[\]]+)\s*\}\}")
_PREV_REF_RE = re.compile(r"\{prev\}|\{\{\s*prev\s*\}\}")
_SHELL_BUILTINS = frozenset({
    "exit", "cd", "export", "unset", "eval", "source", ".", "exec",
    "set", "trap", "shift", "return", "alias", "unalias", "read",
})


class ExecutionContext:
    """Thread-safe variable, step result, and single-pass template engine."""

    def __init__(self, working_dir: Optional[str] = None, variables: Optional[Dict[str, Any]] = None):
        self.working_dir = Path(working_dir or os.getcwd()).resolve()
        self.variables: Dict[str, Any] = dict(variables or {})
        self.step_results: Dict[str, StepResult] = {}
        self.last_step_id: Optional[str] = None
        self._lock = threading.RLock()

    def register_step_result(self, result: StepResult, *, update_last: bool = True):
        with self._lock:
            self.step_results[result.step_id] = result
            if update_last:
                self.last_step_id = result.step_id

    def set_var(self, key: str, value: Any):
        with self._lock:
            self.variables[key] = value

    def get_var(self, key: str, default: Any = None) -> Any:
        with self._lock:
            return self.variables.get(key, default)

    def _resolve_prev_locked(self, prev_step_id: Optional[str]) -> str:
        if prev_step_id == dag.AMBIGUOUS_PREV:
            raise ValueError(
                "ambiguous '{prev}' placeholder with multiple dependencies; reference explicit {{steps.<id>.stdout}}"
            )
        if prev_step_id == "":
            return ""
        eff_prev = prev_step_id if prev_step_id is not None else self.last_step_id
        if eff_prev and eff_prev in self.step_results:
            return self.step_results[eff_prev].stdout.strip()
        return ""

    def render_template(self, text: str, *, prev_step_id: Optional[str] = None) -> str:
        """Single-pass interpolation of {prev} and {{...}} placeholders (no env cascading)."""
        if not text:
            return ""
        with self._lock:
            if prev_step_id == dag.AMBIGUOUS_PREV and _PREV_REF_RE.search(text):
                raise ValueError(
                    "ambiguous '{prev}' placeholder with multiple dependencies; reference explicit {{steps.<id>.stdout}}"
                )
            prev_out = self._resolve_prev_locked(prev_step_id) if _PREV_REF_RE.search(text) else ""

            def replace_match(match: re.Match) -> str:
                raw = match.group(0)
                if raw == "{prev}":
                    return prev_out
                expr = match.group(1).strip()
                if expr == "prev":
                    return prev_out
                val = self._resolve_expression(expr)
                return str(val) if val is not None else raw

            return _TPL_RE.sub(replace_match, text)

    def render_argv(self, text: str, *, prev_step_id: Optional[str] = None) -> Optional[List[str]]:
        """Split a single non-shell command into argv tokens and render placeholders without a shell."""
        if not text or "\n" in text or "\r" in text or "\x00" in text:
            return None
        placeholders: Dict[str, str] = {}

        def _mask(match: re.Match) -> str:
            token = f"__OMNICLI_PH_{len(placeholders)}__"
            placeholders[token] = match.group(0)
            return token

        masked = _TPL_RE.sub(_mask, text)
        if any(ch in masked for ch in ("`", "$", ";", "|", "&", ">", "<", "(", ")", "{", "}")):
            return None
        try:
            tokens = shlex.split(masked, posix=True)
        except ValueError:
            return None
        if not tokens or tokens[0] in _SHELL_BUILTINS or "=" in tokens[0]:
            return None
        out: List[str] = []
        for idx, tok in enumerate(tokens):
            restored = tok
            contains_tpl = False
            for k, v in placeholders.items():
                if k in restored:
                    contains_tpl = True
                    restored = restored.replace(k, v)
            rendered = self.render_template(restored, prev_step_id=prev_step_id)
            if idx == 0 and contains_tpl:
                # Never allow dynamic {prev}/template output to determine the executed binary
                return None
            out.append(rendered)
        return out

    def render_shell_with_env(
        self, text: str, *, prev_step_id: Optional[str] = None
    ) -> Tuple[str, Dict[str, str]]:
        """Bind placeholders into env vars so /bin/sh never parses substituted data as syntax."""
        if not text:
            return "", {}
        extra_env: Dict[str, str] = {}
        out_parts: List[str] = []
        quote = ""
        in_comment = False
        i = 0
        n = len(text)
        while i < n:
            ch = text[i]
            if in_comment:
                out_parts.append(ch)
                if ch == "\n":
                    in_comment = False
                i += 1
                continue
            if quote == "":
                if ch == "#" and (i == 0 or text[i - 1].isspace() or text[i - 1] in (";", "|", "&")):
                    in_comment = True
                    out_parts.append(ch)
                    i += 1
                    continue
                if ch == "\\" and i + 1 < n:
                    out_parts.append(text[i : i + 2])
                    i += 2
                    continue
                if ch in ("'", '"'):
                    quote = ch
                    out_parts.append(ch)
                    i += 1
                    continue
            elif quote == "'" and ch == "'":
                quote = ""
                out_parts.append(ch)
                i += 1
                continue
            elif quote == '"':
                if ch == "\\" and i + 1 < n:
                    out_parts.append(text[i : i + 2])
                    i += 2
                    continue
                if ch == '"':
                    quote = ""
                    out_parts.append(ch)
                    i += 1
                    continue

            m = _TPL_RE.match(text, i)
            if m:
                rendered_val = self.render_template(m.group(0), prev_step_id=prev_step_id)
                var_name = f"_OMNICLI_TPL_{len(extra_env)}"
                extra_env[var_name] = rendered_val
                if quote == "'":
                    out_parts.append(f"'\"${{{var_name}}}\"'")
                elif quote == '"':
                    out_parts.append(f"${{{var_name}}}")
                else:
                    out_parts.append(f'"${{{var_name}}}"')
                i = m.end()
                continue

            out_parts.append(ch)
            i += 1
        return "".join(out_parts), extra_env

    def _resolve_expression(self, expr: str) -> Optional[Any]:
        with self._lock:
            # 1. Project variables
            if expr == "project.dir" or expr == "cwd":
                return str(self.working_dir)
            if expr == "project.name":
                return self.variables.get("project_name", self.working_dir.name)

            # 2. Environment variables: env.VAR_NAME (allowlisted safe subset only)
            if expr.startswith("env."):
                env_key = expr[4:]
                return security.filtered_env(allow_fake_env=False).get(env_key, "")

            # 3. Direct variables: var.NAME or just NAME
            if expr.startswith("var."):
                var_key = expr[4:]
                return self.variables.get(var_key, "")
            if expr in self.variables:
                return self.variables[expr]

            # 4. Step outputs: steps.<step_id>.<attr>
            if expr.startswith("steps."):
                parts = expr.split(".", 2)
                if len(parts) >= 2:
                    step_id = parts[1]
                    attr = parts[2] if len(parts) > 2 else "stdout"

                    if step_id not in self.step_results:
                        return ""

                    res = self.step_results[step_id]

                    if attr == "stdout":
                        return res.stdout
                    if attr == "stdout_trimmed" or attr == "output":
                        return res.stdout.strip()
                    if attr in ["file", "output_file", "path"]:
                        return res.output_file or ""
                    if attr == "stderr":
                        return res.stderr
                    if attr == "exit_code":
                        return res.exit_code
                    if attr == "success":
                        return res.success
                    if attr == "line0" or attr == "first_line":
                        lines = res.stdout.strip().split("\n")
                        return lines[0].strip() if lines else ""

                    # JSON parsing: steps.<step_id>.json.<field>
                    if attr.startswith("json."):
                        json_key = attr[5:]
                        try:
                            data = json.loads(res.stdout)
                            return self._get_nested_key(data, json_key)
                        except Exception:
                            return ""

            return None

    def _get_nested_key(self, data: Any, key_path: str) -> Any:
        keys = key_path.split(".")
        current = data
        for k in keys:
            if isinstance(current, dict):
                current = current.get(k)
            else:
                return ""
        return current

    def evaluate_condition(self, condition: Optional[str]) -> bool:
        """Evaluates simple conditions for steps (fail closed on unknown/escaping checks)."""
        if not condition:
            return True

        cond = condition.strip()

        # Negation
        is_negated = False
        if cond.startswith("not "):
            is_negated = True
            cond = cond[4:].strip()

        # file_exists('path')
        m_file = re.fullmatch(r"file_exists\(['\"]([^'\"]+)['\"]\)", cond)
        if m_file:
            rel = m_file.group(1)
            result = False
            if security.is_within(self.working_dir, rel, allow_root=False, reject_symlinks=True):
                result = security.resolve_within(self.working_dir, rel, reject_symlinks=True).is_file()
            return (not result) if is_negated else result

        # dir_exists('path')
        m_dir = re.fullmatch(r"dir_exists\(['\"]([^'\"]+)['\"]\)", cond)
        if m_dir:
            rel = m_dir.group(1)
            result = False
            if security.is_within(self.working_dir, rel, allow_root=True, reject_symlinks=True):
                result = security.resolve_within(self.working_dir, rel, allow_root=True, reject_symlinks=True).is_dir()
            return (not result) if is_negated else result

        # step_succeeded('step_id')
        m_step = re.fullmatch(r"step_succeeded\(['\"]([^'\"]+)['\"]\)", cond)
        if m_step:
            sid = m_step.group(1)
            with self._lock:
                result = bool(self.step_results.get(sid) and self.step_results[sid].success)
            return (not result) if is_negated else result

        return False
