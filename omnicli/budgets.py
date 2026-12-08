"""Persistent live budget overrides for a team run."""

import hashlib
import hmac
import json
import math
import os
import secrets
from pathlib import Path

from omnicli import paths, security


def control_path(project_dir):
    return paths.project_state_dir(project_dir) / "budget.json"


def _hmac_key() -> bytes:
    key_path = paths.omni_home() / ".budget_hmac"
    with security.file_lock(key_path):
        try:
            security.ensure_private_dir(key_path.parent, mode=0o700)
            if key_path.exists():
                security.verify_owner_and_perms(key_path, fix_perms=True, allow_missing=False)
                raw, _t, _s = security.safe_read_text(key_path, max_bytes=256, reject_symlinks=True)
                k = raw.strip()
                if len(k) >= 32:
                    return bytes.fromhex(k)
        except Exception:
            pass
        key_bytes = secrets.token_bytes(32)
        security.atomic_write_text(key_path, key_bytes.hex() + "\n", mode=0o600, private_parent=True)
        return key_bytes


def _sign_payload(project_dir, data: dict) -> str:
    proj_real = os.path.realpath(str(Path(project_dir).expanduser()))
    clean = {k: v for k, v in sorted(data.items()) if k != "_sig"}
    clean["_project"] = proj_real
    msg = json.dumps(clean, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return hmac.new(_hmac_key(), msg, hashlib.sha256).hexdigest()


def _sanitize_values(raw: dict) -> dict:
    out = {}
    if "max_calls" in raw:
        v = raw["max_calls"]
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            raise ValueError("max_calls must be a non-negative integer")
        iv = int(v)
        if iv < 0:
            raise ValueError("max_calls must be >= 0")
        out["max_calls"] = iv
    if "max_minutes" in raw:
        v = raw["max_minutes"]
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)):
            raise ValueError("max_minutes must be a finite non-negative number")
        fv = float(v)
        if fv < 0:
            raise ValueError("max_minutes must be >= 0")
        out["max_minutes"] = fv
    for k, v in raw.items():
        if k not in ("max_calls", "max_minutes", "_sig", "_project"):
            out[k] = v
    return out


def read_control(project_dir):
    path = control_path(project_dir)
    if not path.exists():
        return {}
    try:
        text, _trunc, _total = security.safe_read_text(path, max_bytes=65536, reject_symlinks=True, allow_missing=True)
        data = json.loads(text) if text else {}
    except (OSError, ValueError, security.SecurityError):
        return {}
    if not isinstance(data, dict):
        return {}
    sig = data.get("_sig")
    if not isinstance(sig, str) or not hmac.compare_digest(sig, _sign_payload(project_dir, data)):
        return {}
    try:
        return _sanitize_values(data)
    except ValueError:
        return {}


def write_control(project_dir, values):
    path = control_path(project_dir)
    clean_updates = _sanitize_values(dict(values or {}))
    with security.file_lock(path):
        data = read_control(project_dir)
        data.update(clean_updates)
        data = _sanitize_values(data)
        data["_sig"] = _sign_payload(project_dir, data)
        security.atomic_write_json(path, data, mode=0o600, sort_keys=True, private_parent=True)
    return {k: v for k, v in data.items() if k != "_sig"}
