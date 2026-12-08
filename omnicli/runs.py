"""
Run registry: an index of every `omnicli team` run on this machine (~/.omnicli/runs.json).

The source of truth for a run is always its own <project>/.omnicli/team/state.json;
the registry only lets commands like `resume`, `continue`, `runs` and `status` find
runs without being told the directory.

Record fields:
  dir            str    absolute project directory (the key)
  goal           str
  project_name   str
  phase          str    planning | planned | running | stopped | complete | incomplete | failed
  lead           str
  workers        [str]
  tasks_total    int
  tasks_done     int
  tasks_failed   int
  round          int
  started_at     float  epoch
  updated_at     float  epoch
  pid            int    process id while phase == "running", else 0
"""

import json
import os
import threading
import time
from pathlib import Path
from typing import Dict, List, Optional

from omnicli import security, storage
from omnicli.paths import project_state_dir, runs_registry_path

_lock = threading.Lock()

UNFINISHED_PHASES = ("planning", "planned", "running", "stopped", "incomplete", "failed")


def _safe_int(val, default: int = 0) -> int:
    if isinstance(val, bool):
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _safe_float(val, default: float = 0.0) -> float:
    if isinstance(val, bool):
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _normalize_record(key: str, raw: Dict) -> Optional[Dict]:
    if not isinstance(raw, dict):
        return None
    d = str(raw.get("dir") or key or "").strip()
    if not d:
        return None
    workers_raw = raw.get("workers")
    workers = [str(w) for w in workers_raw] if isinstance(workers_raw, list) else []
    out = dict(raw)
    out["dir"] = d
    out["goal"] = str(raw.get("goal") or "")
    out["project_name"] = str(raw.get("project_name") or Path(d).name)
    out["phase"] = str(raw.get("phase") or "planned")
    out["lead"] = str(raw.get("lead") or "")
    out["workers"] = workers
    out["tasks_total"] = _safe_int(raw.get("tasks_total"), 0)
    out["tasks_done"] = _safe_int(raw.get("tasks_done"), 0)
    out["tasks_failed"] = _safe_int(raw.get("tasks_failed"), 0)
    out["round"] = _safe_int(raw.get("round"), 1)
    out["started_at"] = _safe_float(raw.get("started_at"), 0.0)
    out["updated_at"] = _safe_float(raw.get("updated_at"), 0.0)
    out["pid"] = _safe_int(raw.get("pid"), 0)
    return out


def _load() -> Dict[str, Dict]:
    data, _warn = storage.read_json_object(runs_registry_path(), quarantine_corrupt=False)
    out: Dict[str, Dict] = {}
    for k, v in data.items():
        norm = _normalize_record(str(k), v)
        if norm is not None:
            out[str(k)] = norm
    return out


def _save(data: Dict[str, Dict]) -> None:
    path = runs_registry_path()
    security.atomic_write_json(path, data, mode=0o600, private_parent=True)


def register_run(record: Dict) -> None:
    """Insert or update a run (keyed by its absolute dir). Never raises."""
    try:
        d = str(Path(record["dir"]).expanduser().resolve())
        with _lock:
            def _update(data: Dict) -> None:
                prev = data.get(d) if isinstance(data.get(d), dict) else {}
                merged = dict(prev, **record)
                merged["dir"] = d
                merged["updated_at"] = time.time()
                norm = _normalize_record(d, merged)
                if norm is not None:
                    data[d] = norm

            storage.update_json_locked(runs_registry_path(), _update)
    except Exception:
        pass


def forget_run(project_dir) -> bool:
    d = str(Path(project_dir).expanduser().resolve())
    with _lock:
        def _rm(data: Dict) -> bool:
            if d in data:
                del data[d]
                return True
            return False

        return storage.update_json_locked(runs_registry_path(), _rm)


def pid_alive(pid: int) -> bool:
    if not pid or isinstance(pid, bool):
        return False
    try:
        p = int(pid)
    except (TypeError, ValueError):
        return False
    if p <= 0:
        return False
    try:
        os.kill(p, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return False
    except Exception:
        return False


def list_runs(include_missing: bool = False) -> List[Dict]:
    """Runs newest-first. Each record gets 'exists' (state.json present) and 'alive' (pid running)."""
    out = []
    for rec in _load().values():
        rec = dict(rec)
        rec["exists"] = (project_state_dir(rec["dir"]) / "state.json").exists()
        rec["alive"] = rec.get("phase") == "running" and pid_alive(rec.get("pid", 0))
        if rec["exists"] or include_missing:
            out.append(rec)
    out.sort(key=lambda r: r.get("updated_at", 0), reverse=True)
    return out


def most_recent_run(unfinished_only: bool = False) -> Optional[Dict]:
    for rec in list_runs():
        if unfinished_only and rec.get("phase") not in UNFINISHED_PHASES:
            continue
        return rec
    return None


def find_run(ref: str) -> Optional[Dict]:
    """Resolve a user reference: a 1-based index from `omnicli runs`, a directory path,
    or a case-insensitive substring of the project name / goal (most recent match wins)."""
    runs = list_runs()
    ref = (ref or "").strip()
    if not ref:
        return runs[0] if runs else None
    if ref.isdigit():
        i = int(ref)
        return runs[i - 1] if 1 <= i <= len(runs) else None
    p = Path(ref).expanduser()
    if p.exists():
        d = str(p.resolve())
        for r in runs:
            if r["dir"] == d:
                return r
        if (project_state_dir(d) / "state.json").exists():
            return {"dir": d, "exists": True, "alive": False}
    low = ref.lower()
    for r in runs:
        if low in str(r.get("project_name", "")).lower() or low in str(r.get("goal", "")).lower() \
                or low in Path(r["dir"]).name.lower():
            return r
    return None


def load_state(project_dir) -> Optional[Dict]:
    """Read a run's state.json safely (None if missing, symlinked, or corrupt)."""
    try:
        sdir = project_state_dir(project_dir)
        path = sdir / "state.json"
        if not path.exists():
            return None
        data, warn = storage.read_json_object(path, quarantine_corrupt=False, max_bytes=10_000_000, root=sdir)
        return data if (data and not warn) else None
    except Exception:
        return None
