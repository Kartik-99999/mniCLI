"""Locked, validated, corruption-quarantining JSON persistence helpers (REL-05, REL-06)."""

import json
import os
from pathlib import Path
import time
from typing import Any, Callable, Dict, Optional, Tuple, TypeVar, Union

from omnicli import security

T = TypeVar("T")


def quarantine_corrupt_file(path: Union[str, Path]) -> Optional[Path]:
    """Safely rename a malformed non-symlink file to <name>.corrupt-<ts> (0o600)."""
    p = Path(path).expanduser()
    try:
        if not os.path.lexists(str(p)) or os.path.islink(str(p)):
            return None
        stamp = time.strftime("%Y%m%d-%H%M%S")
        candidate = p.with_name(f"{p.name}.corrupt-{stamp}")
        n = 1
        while os.path.lexists(str(candidate)):
            n += 1
            candidate = p.with_name(f"{p.name}.corrupt-{stamp}-{n}")
        os.replace(str(p), str(candidate))
        try:
            os.chmod(str(candidate), 0o600)
        except OSError:
            pass
        return candidate
    except OSError:
        return None


def read_json_object(
    path: Union[str, Path],
    *,
    quarantine_corrupt: bool = True,
    max_bytes: int = 10_000_000,
    root: Optional[Union[str, Path]] = None,
) -> Tuple[Dict[str, Any], Optional[str]]:
    """Read a JSON object from disk cleanly; quarantines malformed JSON files instead of losing data."""
    p = Path(path).expanduser()
    try:
        if not os.path.lexists(str(p)):
            return {}, None
        text, _trunc, _total = security.safe_read_text(
            p, root=root, max_bytes=max_bytes, reject_symlinks=True, allow_missing=True
        )
        if not text.strip():
            return {}, None
        data = json.loads(text)
    except security.SecurityError as ex:
        return {}, f"refused unsafe file {p}: {ex}"
    except (OSError, ValueError) as ex:
        q = quarantine_corrupt_file(p) if quarantine_corrupt else None
        msg = f"corrupt JSON in {p} ({ex})" + (f"; quarantined to {q.name}" if q else "")
        return {}, msg

    if not isinstance(data, dict):
        q = quarantine_corrupt_file(p) if quarantine_corrupt else None
        msg = f"expected JSON object in {p}" + (f"; quarantined to {q.name}" if q else "")
        return {}, msg
    return data, None


def update_json_locked(
    path: Union[str, Path],
    updater: Callable[[Dict[str, Any]], T],
    *,
    mode: int = 0o600,
    sort_keys: bool = False,
    private_parent: bool = True,
    quarantine_corrupt: bool = True,
    root: Optional[Union[str, Path]] = None,
) -> T:
    """Perform a cross-process locked (flock + RLock) read-modify-write on a JSON object."""
    p = Path(path).expanduser()
    if private_parent:
        security.ensure_private_dir(p.parent, mode=0o700)
    with security.file_lock(p):
        current, _warn = read_json_object(p, quarantine_corrupt=quarantine_corrupt, root=root)
        updated_copy = dict(current)
        result = updater(updated_copy)
        security.atomic_write_json(
            p,
            updated_copy,
            mode=mode,
            sort_keys=sort_keys,
            private_parent=private_parent,
            root=root,
        )
        return result
