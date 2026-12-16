"""
User defaults for OmniCLI (~/.omnicli/config.json), like Claude Code's settings.

Any `omnicli team` flag the user doesn't pass falls back to these. Explicit
command-line flags always win.

    omnicli config set lead claude
    omnicli config set jobs 3
    omnicli config set models.claude opus
    omnicli config set lead_models.claude sonnet
"""

import math
from typing import Any, Dict, Optional

from omnicli import storage
from omnicli.paths import settings_path

# key -> (type, default, help). Dict-typed keys hold per-agent values: "models.claude".
SCHEMA: Dict[str, tuple] = {
    "lead": (str, None, "AI CLI that plans and reviews (default: best available)"),
    "workers": (list, None, "AI CLIs that do the work, e.g. claude,agy,muse (default: all ready)"),
    "jobs": (int, 2, "tasks that may run at the same time"),
    "rounds": (int, 2, "max work rounds including lead follow-ups"),
    "retries": (int, 1, "revision attempts per task after a lead review"),
    "max_tasks": (int, 10, "most tasks the lead may plan per round"),
    "task_timeout": (float, 25.0, "minutes before a worker is stopped"),
    "lead_timeout": (float, 10.0, "minutes before a lead call is stopped"),
    "review": (bool, True, "lead reviews each task"),
    "git": (bool, True, "git checkpoint after each task"),
    "auto_approve": (bool, False, "start without confirming the plan (like -y)"),
    "max_calls": (int, 0, "stop a run after this many AI calls (0 = no limit)"),
    "max_minutes": (float, 0.0, "stop a run after this many minutes (0 = no limit)"),
    "models": (dict, {}, "per-agent model, e.g. models.claude=opus"),
    "lead_models": (dict, {}, "per-agent lead model, e.g. lead_models.claude=opus (overrides models.<agent> for lead calls)"),
    "effort": (dict, {}, "per-agent reasoning effort, e.g. effort.agy=high"),
    "lead_effort": (dict, {}, "per-agent lead reasoning effort, e.g. lead_effort.codex=xhigh"),
    "verify_policy": (str, "strict", "strict = only plain test commands may run as checks; trust = run any (unsafe)"),
    "verify_sandbox": (bool, True, "run verify checks in OS sandbox (macOS sandbox-exec / Linux bwrap) with no network or outside writes"),
    "env_passthrough": (list, None, "extra environment variables AI tools may see, e.g. AWS_PROFILE,MY_TOKEN"),
    "memory_scope": (str, "project", "project = lessons stay in their project; global = shared across projects"),
    "office": (str, "on", "chat starts the live office: on = print its link, open = also open the browser, off = don't start it"),
}

# string settings with a fixed set of values
CHOICES: Dict[str, tuple] = {
    "office": ("on", "open", "off"),
    "verify_policy": ("strict", "trust"),
    "memory_scope": ("project", "global"),
}

_INT_BOUNDS: Dict[str, tuple] = {
    "jobs": (1, 64),
    "rounds": (1, 100),
    "retries": (0, 20),
    "max_tasks": (1, 500),
    "max_calls": (0, 100_000),
}
_FLOAT_BOUNDS: Dict[str, tuple] = {
    "task_timeout": (0.01, 1440.0),
    "lead_timeout": (0.01, 1440.0),
    "max_minutes": (0.0, 10080.0),
}

_TRUE = {"1", "true", "yes", "on", "y"}
_FALSE = {"0", "false", "no", "off", "n"}


class SettingsError(ValueError):
    pass


def defaults() -> Dict[str, Any]:
    return {k: (dict(v[1]) if isinstance(v[1], dict) else v[1]) for k, v in SCHEMA.items()}


def _validate_value(top: str, val: Any) -> Any:
    typ = SCHEMA[top][0]
    if val is None:
        if top in ("lead", "workers", "env_passthrough"):
            return None
        raise SettingsError(f"'{top}' cannot be null")
    if typ is bool:
        if isinstance(val, bool):
            return val
        raise SettingsError(f"'{top}' must be true or false")
    if typ is int:
        if isinstance(val, bool) or not isinstance(val, int):
            raise SettingsError(f"'{top}' must be a whole number")
        lo, hi = _INT_BOUNDS.get(top, (None, None))
        if lo is not None and val < lo:
            raise SettingsError(f"'{top}' must be at least {lo} (got {val})")
        if hi is not None and val > hi:
            raise SettingsError(f"'{top}' must be at most {hi} (got {val})")
        return val
    if typ is float:
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            raise SettingsError(f"'{top}' must be a number")
        fval = float(val)
        if not math.isfinite(fval):
            raise SettingsError(f"'{top}' must be a finite number")
        lo, hi = _FLOAT_BOUNDS.get(top, (None, None))
        if lo is not None and fval < lo:
            raise SettingsError(f"'{top}' must be at least {lo} (got {fval})")
        if hi is not None and fval > hi:
            raise SettingsError(f"'{top}' must be at most {hi} (got {fval})")
        return fval
    if typ is list:
        if not isinstance(val, list):
            raise SettingsError(f"'{top}' must be a list of strings")
        return [str(x).strip() for x in val if str(x).strip()]
    if typ is dict:
        if not isinstance(val, dict):
            raise SettingsError(f"'{top}' must be an object")
        return {str(k): str(v) for k, v in val.items() if str(k).strip()}
    if not isinstance(val, str):
        raise SettingsError(f"'{top}' must be a string")
    s = val.strip()
    if top in CHOICES:
        low = s.lower()
        if low not in CHOICES[top]:
            raise SettingsError(f"'{top}' must be one of: {', '.join(CHOICES[top])}")
        return low
    return s


def load_raw() -> Dict[str, Any]:
    data, _warn = storage.read_json_object(settings_path(), quarantine_corrupt=False)
    return data


def load() -> Dict[str, Any]:
    """Defaults merged with validated saved values (invalid disk values safely fall back)."""
    merged = defaults()
    for k, v in load_raw().items():
        if k not in SCHEMA:
            continue
        try:
            merged[k] = _validate_value(k, v)
        except SettingsError:
            continue
    return merged


def get(key: str, fallback: Any = None) -> Any:
    top, _, sub = key.partition(".")
    value = load().get(top, fallback)
    if sub:
        return value.get(sub, fallback) if isinstance(value, dict) else fallback
    return value


def coerce(key: str, raw: Any) -> Any:
    """Convert and validate a CLI/programmatic setting value; raise SettingsError if invalid."""
    top, _, sub = key.partition(".")
    if top not in SCHEMA:
        raise SettingsError(f"unknown setting '{top}'. Known: {', '.join(sorted(SCHEMA))}")
    typ = SCHEMA[top][0]
    if typ is dict:
        if not sub:
            raise SettingsError(f"'{top}' is per-agent: use {top}.<agent>, e.g. {top}.claude")
        return str(raw)
    if sub:
        raise SettingsError(f"'{top}' has no sub-keys")
    if not isinstance(raw, str):
        return _validate_value(top, raw)
    s = raw.strip()
    if typ is bool:
        if s.lower() in _TRUE:
            return True
        if s.lower() in _FALSE:
            return False
        raise SettingsError(f"'{top}' must be true or false")
    if typ is int:
        try:
            parsed = int(s)
        except ValueError:
            raise SettingsError(f"'{top}' must be a whole number")
        return _validate_value(top, parsed)
    if typ is float:
        try:
            parsed_f = float(s)
        except ValueError:
            raise SettingsError(f"'{top}' must be a number")
        return _validate_value(top, parsed_f)
    if typ is list:
        return [x.strip() for x in s.split(",") if x.strip()]
    return _validate_value(top, s)


def _write(data: Dict[str, Any]) -> None:
    storage.update_json_locked(settings_path(), lambda cur: (cur.clear(), cur.update(data)))


def set_value(key: str, raw: Any) -> Any:
    value = coerce(key, raw)
    top, _, sub = key.partition(".")

    def _apply(data: Dict[str, Any]) -> Any:
        if sub:
            d = data.get(top) if isinstance(data.get(top), dict) else {}
            d[sub] = value
            data[top] = d
        else:
            data[top] = value
        return value

    return storage.update_json_locked(settings_path(), _apply)


def unset(key: str) -> bool:
    top, _, sub = key.partition(".")

    def _remove(data: Dict[str, Any]) -> bool:
        if sub:
            d = data.get(top)
            if isinstance(d, dict) and sub in d:
                del d[sub]
                return True
            return False
        if top in data:
            del data[top]
            return True
        return False

    return storage.update_json_locked(settings_path(), _remove)


def pick(cli_value: Optional[Any], key: str) -> Any:
    """CLI flag if given (not None), else the saved/default setting."""
    return cli_value if cli_value is not None else get(key)
