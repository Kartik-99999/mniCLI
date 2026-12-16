"""Centralized security primitives for OmniCLI (Python 3.9+ stdlib only).

Provides fail-closed path/symlink containment, private owner-only atomic file
persistence with cross-process locking, secret/PII redaction, child environment
filtering, safe git argv/env helpers, terminal control-sequence stripping, and
untrusted adapter/state validation.
"""

from __future__ import annotations

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import threading
from typing import Any, Dict, Iterable, Iterator, List, Optional, Set, Tuple, Union
import urllib.parse


class SecurityError(ValueError):
    """Raised when a security policy, boundary, or validation check fails."""


SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
SAFE_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,127}$")
SAFE_EFFORT_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,31}$")

DANGEROUS_ADAPTER_FLAGS: Tuple[str, ...] = (
    "--dangerously-skip-permissions",
    "bypasspermissions",
    "--yolo",
    "--dangerously-bypass-approvals-and-sandbox",
    "--trust-all-tools",
    "--allow-all",
    "--full-auto",
    "danger-full-access",
)

DANGEROUS_ENV_VARS: frozenset = frozenset({
    "LD_PRELOAD",
    "LD_LIBRARY_PATH",
    "LD_AUDIT",
    "LD_ORIGIN_PATH",
    "LD_DYNAMIC_WEAK",
    "DYLD_INSERT_LIBRARIES",
    "DYLD_LIBRARY_PATH",
    "DYLD_FRAMEWORK_PATH",
    "DYLD_FALLBACK_LIBRARY_PATH",
    "PYTHONPATH",
    "PYTHONSTARTUP",
    "PYTHONHOME",
    "PYTHONINSPECT",
    "PYTHONUSERBASE",
    "PYTHONBREAKPOINT",
    "NODE_OPTIONS",
    "RUBYOPT",
    "RUBYLIB",
    "PERL5OPT",
    "PERL5LIB",
    "PERL5DB",
    "JAVA_TOOL_OPTIONS",
    "_JAVA_OPTIONS",
    "JDK_JAVA_OPTIONS",
    "MAVEN_OPTS",
    "GRADLE_OPTS",
    "DOTNET_STARTUP_HOOKS",
    "CORECLR_ENABLE_PROFILING",
    "CORECLR_PROFILER_PATH",
    "GOFLAGS",
    "CC",
    "CXX",
    "RUSTC_WRAPPER",
    "PYTEST_ADDOPTS",
    "NPM_CONFIG_SCRIPT_SHELL",
    "NPM_CONFIG_USERCONFIG",
    "NPM_CONFIG_NODE_OPTIONS",
    "MAKEFLAGS",
    "GNUMAKEFLAGS",
    "OPENSSL_CONF",
    "SSLKEYLOGFILE",
    "BASH_ENV",
    "BASHOPTS",
    "PS4",
    "ZDOTDIR",
    "ENV",
    "CDPATH",
    "IFS",
    "GLOBIGNORE",
    "PROMPT_COMMAND",
    "SHELLOPTS",
    "GIT_CONFIG",
    "GIT_CONFIG_GLOBAL",
    "GIT_CONFIG_SYSTEM",
    "GIT_CONFIG_PARAMETERS",
    "GIT_CONFIG_COUNT",
    "GIT_CONFIG_KEY_0",
    "GIT_CONFIG_VALUE_0",
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_EXEC_PATH",
    "GIT_EXTERNAL_DIFF",
    "GIT_TEMPLATE_DIR",
    "GIT_SSH",
    "GIT_SSH_COMMAND",
    "GIT_ASKPASS",
    "SSH_ASKPASS",
    "GIT_PROXY_COMMAND",
    "OMNICLI_HOME",
    "CLAUDECODE",
    "CLAUDE_CODE_ENTRYPOINT",
})

_DANGEROUS_ENV_PREFIXES: Tuple[str, ...] = ("LD_", "DYLD_", "BASH_FUNC_", "CARGO_TARGET_")
_DISALLOWED_OVERRIDE_ENV_VARS: frozenset = frozenset({"HOME", "SHELL"})

_BASE_ALLOWED_ENV: Tuple[str, ...] = (
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "SHELL",
    "LANG",
    "TERM",
    "TMPDIR",
    "TEMP",
    "TMP",
    "XDG_CONFIG_HOME",
    "XDG_CACHE_HOME",
    "XDG_STATE_HOME",
    "XDG_DATA_HOME",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "no_proxy",
    "ALL_PROXY",
    "all_proxy",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "NODE_EXTRA_CA_CERTS",
    "SYSTEMROOT",
    "COMSPEC",
    "PATHEXT",
    "WINDIR",
)

_PROXY_ENV_NAMES: frozenset = frozenset({
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
})

_LOCK_REGISTRY_GUARD = threading.Lock()
_LOCK_REGISTRY: Dict[str, threading.RLock] = {}
_LOCK_LOCAL = threading.local()

# ANSI CSI, OSC, and residual ESC/C0/C1 control sequences
_ANSI_ESC_RE = re.compile(
    r"\x1b(?:"
    r"\[[0-?]*[ -/]*[@-~]"
    r"|\][^\x07\x1b]*(?:\x07|\x1b\\)"
    r"|P[^\x1b]*\x1b\\"
    r"|_[^\x1b]*\x1b\\"
    r"|\^[^\x1b]*\x1b\\"
    r"|[@-Z\\-_]"
    r"|[ -/]+[@-~]"
    r")"
)
_CTRL_ALL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_CTRL_KEEP_NL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")

# Secret & PII redaction rules (ordered most specific -> general)
_PEM_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|$)"
)
_WEBHOOK_RE = re.compile(
    r"https://(?:hooks\.slack\.com/services/[A-Za-z0-9/_-]+|"
    r"discord(?:app)?\.com/api/webhooks/[0-9]+/[A-Za-z0-9_-]+)"
)
_CRED_URI_RE = re.compile(
    r"\b([A-Za-z][A-Za-z0-9+.-]*://)([^/\s'\"<>@]+(?::[^/\s'\"<>@]+)?)@"
)
_PREF_SECRET_RE = re.compile(
    r"(?:"
    r"\bsk-(?:proj-|ant-|svcacct-|admin-)?[A-Za-z0-9._-]{16,}"
    r"|\b(?:sk|rk|pk)_(?:live|test)_[A-Za-z0-9]{12,}"
    r"|\bgh[pousr]_[A-Za-z0-9_]{20,}"
    r"|\bgithub_pat_[A-Za-z0-9_]{20,}"
    r"|\bglpat-[A-Za-z0-9_-]{16,}"
    r"|\b(?:AKIA|ASIA|AROA|AIDA)[0-9A-Z]{16}\b"
    r"|\bxox[abprs]-[A-Za-z0-9-]{10,}"
    r"|\bAIza[0-9A-Za-z_-]{25,}"
    r"|\bya29\.[0-9A-Za-z_-]{20,}"
    r"|\bnpm_[A-Za-z0-9]{20,}"
    r"|\bpypi-AgEI[A-Za-z0-9_-]{20,}"
    r"|\bhf_[A-Za-z0-9]{20,}"
    r"|\bhvs\.[A-Za-z0-9_-]{16,}"
    r"|\bSG\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}"
    r"|\bdo[po]_v1_[A-Za-z0-9]{20,}"
    r"|\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"
    r")"
)
_AUTH_HDR_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_-])([\"']?)((?:Authorization|X-OmniCLI-Key|Proxy-Authorization))\1\s*:\s*"
    r"([\"']?)(?:(?:Bearer|Basic|Token|ApiKey)\s+)?([A-Za-z0-9._~+/=-]{6,})\3"
)
_BEARER_RE = re.compile(r"(?i)\b(Bearer|Basic)\s+([A-Za-z0-9._~+/=-]{12,})")
_SCHEMELESS_CRED_RE = re.compile(r"(?i)\b([A-Za-z0-9._-]+):([^\s/@'\"]{3,})@([A-Za-z0-9.-]+(?::\d+)?)")
_KV_SECRET_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_-])([\"']?)([A-Za-z0-9_-]*?(?:api[_-]?key|access[_-]?key|access[_-]?token|"
    r"api[_-]?token|id[_-]?token|bot[_-]?token|private[_-]?token|secret(?:_?key)?|auth[_-]?token|"
    r"refresh[_-]?token|client[_-]?secret|private[_-]?key|signing[_-]?key|password|passwd|"
    r"credential|session[_-]?id|cookie|database_url|bearer_token|[_-]token|token)[A-Za-z0-9_-]*)\1"
    r"(\s*(?:=|:)\s*)"
    r'("(?:\\.|[^"\\\r\n])*"|\'(?:\\.|[^\'\\\r\n])*\'|[^\s,;`\'"<>]+)'
)
_CLI_FLAG_SECRET_RE = re.compile(
    r"(?i)(--(?:token|api-key|apikey|secret|password|passwd|auth-token|client-secret|key))"
    r'(=|\s+)("(?:\\.|[^"\\\r\n])*"|\'(?:\\.|[^\'\\\r\n])*\'|[^\s\'"<>]+)'
)
_HIGH_ENTROPY_RE = re.compile(
    r"(?<![A-Za-z0-9_+=/:-])(?=[A-Za-z0-9_+/=-]{32,})(?![0-9a-f]{32,64}\b)[A-Za-z0-9_+/=-]{32,}(?![A-Za-z0-9_+/=-])"
)
_EMAIL_RE = re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b")
_POSIX_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_+=.-])(?:"
    r"/(?:Users|home|private|var|tmp|opt|etc|Volumes|mnt|root|Library|Applications|srv)"
    r"/[^\s'\"`)<>]+"
    r"|[A-Za-z]:\\Users\\[^\s'\"`)<>]+"
    r")"
)
_TILDE_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])~/(?:[^\s'\"`)<>]*)")

_KV_HINT_TOKENS = ("key", "token", "secret", "pass", "credential", "session", "cookie", "database_url")
_CLI_FLAG_HINT_TOKENS = ("token", "key", "secret", "pass")
_SAFE_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_SAFE_READ_MODE_MAX = 0o600


def _thread_lock_for(path_key: str) -> threading.RLock:
    with _LOCK_REGISTRY_GUARD:
        lock = _LOCK_REGISTRY.get(path_key)
        if lock is None:
            lock = threading.RLock()
            _LOCK_REGISTRY[path_key] = lock
        return lock


def validate_safe_id(value: str, label: str = "id") -> str:
    """Validate that an identifier contains only safe filename/key characters."""
    if not isinstance(value, str):
        raise SecurityError(f"{label} must be a string")
    text = value.strip()
    if not text or "\x00" in text or "/" in text or "\\" in text or ".." in text:
        raise SecurityError(f"invalid {label}: {value!r}")
    if text in {".", ".."} or not SAFE_ID_RE.fullmatch(text):
        raise SecurityError(f"invalid {label}: {value!r}")
    return text


def sanitize_id_token(value: str, fallback: str = "item", max_len: int = 40) -> str:
    """Normalize an untrusted string into a SAFE_ID_RE-compliant identifier."""
    raw = str(value or "").strip()
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "-", raw).strip(".-")
    cleaned = cleaned.replace("..", "-")
    cleaned = cleaned[:max_len].strip(".-")
    if not cleaned or not SAFE_ID_RE.fullmatch(cleaned):
        fb = re.sub(r"[^A-Za-z0-9_.-]+", "-", fallback).strip(".-") or "item"
        return fb[:max_len]
    return cleaned


def _strip_known_root(cand: Path, roots: Iterable[Path]) -> Optional[Tuple[Path, Path]]:
    for root in roots:
        try:
            rel = cand.relative_to(root)
            return root, rel
        except ValueError:
            continue
    return None


_MACOS_SYSTEM_LINKS: Tuple[Tuple[str, str], ...] = (
    ("/tmp", "/private/tmp"),
    ("/var", "/private/var"),
    ("/etc", "/private/etc"),
)


def _is_macos_sys_link(p: Path) -> bool:
    s = str(p)
    if not os.path.islink(s):
        return False
    try:
        real = os.path.realpath(s)
    except OSError:
        return False
    return any(s == src and real == dst for src, dst in _MACOS_SYSTEM_LINKS)


def _normalize_macos_sys_prefix(p: Path) -> Path:
    s = str(p)
    for src, dst in _MACOS_SYSTEM_LINKS:
        if s == src or s.startswith(src + "/"):
            cand_src = Path(src)
            if _is_macos_sys_link(cand_src):
                return Path(dst + s[len(src):])
    return p


def has_symlink_component(
    path: Union[str, Path],
    root: Optional[Union[str, Path]] = None,
) -> bool:
    """Return True if path (below root, if provided) traverses or names a symlink."""
    try:
        cand = Path(path).expanduser()
        if (root is None or cand.is_absolute()) and os.path.islink(str(cand)):
            return True
        if root is not None:
            root_orig = Path(root).expanduser()
            root_real = Path(os.path.realpath(str(root_orig)))
            if not cand.is_absolute():
                cur = root_real
                for part in cand.parts:
                    if part in ("", "."):
                        continue
                    cur = cur / part
                    if os.path.islink(str(cur)):
                        return True
                return False
            cand_norm = _normalize_macos_sys_prefix(cand)
            matched = _strip_known_root(cand, (root_real, root_orig)) or _strip_known_root(
                cand_norm, (root_real, root_orig)
            )
            if matched is not None:
                base, rel = matched
                cur = base
                for part in rel.parts:
                    if part in ("", "."):
                        continue
                    cur = cur / part
                    if os.path.islink(str(cur)):
                        return True
                return False
            # Fallback: walk path components skipping only legitimate macOS top-level sys links
            cur = Path(cand.anchor)
            for part in cand.parts:
                if part in ("", ".", cand.anchor):
                    continue
                cur = cur / part
                if os.path.islink(str(cur)) and not _is_macos_sys_link(cur):
                    return True
            return False
        cur = Path(cand.anchor) if cand.is_absolute() else Path(".")
        for part in cand.parts:
            if part in ("", ".", cand.anchor):
                continue
            cur = cur / part
            if os.path.islink(str(cur)) and not _is_macos_sys_link(cur):
                return True
        return False
    except OSError:
        return True


def resolve_within(
    root: Union[str, Path],
    candidate: Union[str, Path],
    *,
    allow_root: bool = False,
    reject_symlinks: bool = True,
) -> Path:
    """Resolve candidate and verify it stays strictly within root (unless allow_root)."""
    root_str = str(root)
    cand_str = str(candidate)
    if "\x00" in root_str or "\x00" in cand_str:
        raise SecurityError("null byte in path")
    root_orig = Path(root_str).expanduser()
    root_real = Path(os.path.realpath(str(root_orig)))
    cand_raw = Path(cand_str).expanduser()

    if cand_raw.is_absolute():
        raw_target = cand_raw
    else:
        raw_target = root_real / cand_raw

    if reject_symlinks:
        if has_symlink_component(cand_raw, root=root_orig):
            raise SecurityError(f"symlink component rejected: {candidate}")
        if os.path.islink(str(raw_target)):
            raise SecurityError(f"symlink rejected: {candidate}")

    try:
        target_real = Path(os.path.realpath(str(raw_target)))
    except OSError as ex:
        raise SecurityError(f"cannot resolve path {candidate}: {ex}")

    if target_real == root_real:
        if allow_root:
            return target_real
        raise SecurityError(f"path points to root itself: {candidate}")
    try:
        rel = target_real.relative_to(root_real)
    except ValueError:
        raise SecurityError(f"path escapes boundary {root_real}: {candidate}")

    if reject_symlinks:
        cur = root_real
        for part in rel.parts:
            cur = cur / part
            if os.path.islink(str(cur)):
                raise SecurityError(f"resolved path traverses symlink: {cur}")
    return target_real


def is_within(
    root: Union[str, Path],
    candidate: Union[str, Path],
    *,
    allow_root: bool = False,
    reject_symlinks: bool = True,
) -> bool:
    """Boolean convenience wrapper around resolve_within()."""
    try:
        resolve_within(root, candidate, allow_root=allow_root, reject_symlinks=reject_symlinks)
        return True
    except (SecurityError, OSError, ValueError):
        return False


def ensure_private_dir(path: Union[str, Path], mode: int = 0o700) -> Path:
    """Create path cleanly with owner-only directory permissions, rejecting non-OS symlinks."""
    p = Path(path).expanduser()
    if "\x00" in str(p):
        raise SecurityError("null byte in directory path")
    if has_symlink_component(p):
        raise SecurityError(f"refusing symlinked directory path: {p}")

    missing: List[Path] = []
    cur = p
    while not cur.exists() and not os.path.islink(str(cur)):
        parent = cur.parent
        if parent == cur:
            break
        missing.append(cur)
        cur = parent
    if os.path.islink(str(cur)) and not _is_macos_sys_link(cur):
        raise SecurityError(f"refusing symlinked ancestor directory: {cur}")
    for d in reversed(missing):
        d.mkdir(mode=mode, exist_ok=True)
        try:
            os.chmod(str(d), mode)
        except OSError:
            pass

    st = os.lstat(str(p))
    if stat.S_ISLNK(st.st_mode):
        raise SecurityError(f"refusing symlinked directory: {p}")
    if not stat.S_ISDIR(st.st_mode):
        raise SecurityError(f"not a directory: {p}")
    euid = os.geteuid()
    if euid != 0 and st.st_uid != euid:
        raise SecurityError(f"directory not owned by current user: {p}")
    if stat.S_IMODE(st.st_mode) & 0o077:
        os.chmod(str(p), mode)
    return p


def verify_owner_and_perms(
    path: Union[str, Path],
    *,
    fix_perms: bool = False,
    allow_missing: bool = True,
    max_mode: int = _SAFE_READ_MODE_MAX,
) -> None:
    """Verify file is non-symlink regular file owned by current UID with safe perms."""
    p = Path(path).expanduser()
    try:
        st = os.lstat(str(p))
    except FileNotFoundError:
        if allow_missing:
            return
        raise SecurityError(f"missing security-sensitive file: {p}")
    if stat.S_ISLNK(st.st_mode):
        raise SecurityError(f"refusing symlinked file: {p}")
    if not stat.S_ISREG(st.st_mode):
        raise SecurityError(f"refusing non-regular file: {p}")
    euid = os.geteuid()
    if euid != 0 and st.st_uid != euid:
        raise SecurityError(f"file not owned by current user: {p}")
    imode = stat.S_IMODE(st.st_mode)
    if imode & 0o077:
        if fix_perms:
            os.chmod(str(p), max_mode)
        else:
            raise SecurityError(f"excessive permissions ({oct(imode)}) on {p}")


@contextmanager
def file_lock(path: Union[str, Path]) -> Iterator[None]:
    """Cross-process & re-entrant intra-process exclusive advisory lock using sidecar .lock file."""
    p = Path(path).expanduser()
    if has_symlink_component(p.parent):
        raise SecurityError(f"refusing symlinked lock directory: {p.parent}")
    p.parent.mkdir(parents=True, exist_ok=True)
    lock_path = p.with_name(f".{p.name}.lock")
    if os.path.islink(str(lock_path)):
        raise SecurityError(f"refusing symlinked lock file: {lock_path}")
    lock_key = os.path.realpath(str(lock_path))
    held = getattr(_LOCK_LOCAL, "held", None)
    if held is None:
        held = {}
        _LOCK_LOCAL.held = held
    tlock = _thread_lock_for(lock_key)
    with tlock:
        depth = held.get(lock_key, 0)
        if depth > 0:
            held[lock_key] = depth + 1
            try:
                yield
            finally:
                held[lock_key] -= 1
            return
        flags = os.O_CREAT | os.O_RDWR | _SAFE_O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(str(lock_path), flags, 0o600)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise SecurityError(f"refusing non-regular lock file: {lock_path}")
            if hasattr(os, "geteuid") and st.st_uid != os.geteuid():
                raise SecurityError(f"lock file {lock_path} not owned by current user")
            os.fchmod(fd, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
            held[lock_key] = 1
            try:
                yield
            finally:
                held.pop(lock_key, None)
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def safe_read_text(
    path: Union[str, Path],
    *,
    root: Optional[Union[str, Path]] = None,
    max_bytes: int = 2_000_000,
    reject_symlinks: bool = True,
    allow_missing: bool = False,
) -> Tuple[str, bool, int]:
    """Safely read up to max_bytes from a regular file (O_NOFOLLOW when reject_symlinks)."""
    p = Path(path).expanduser()
    if root is not None:
        p = resolve_within(root, p, reject_symlinks=reject_symlinks)
    elif reject_symlinks and has_symlink_component(p):
        raise SecurityError(f"symlink rejected: {path}")

    flags = os.O_RDONLY | (_SAFE_O_NOFOLLOW if reject_symlinks else 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(str(p), flags)
    except FileNotFoundError:
        if allow_missing:
            return "", False, 0
        raise
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise SecurityError(f"refusing non-regular file: {p}")
        total = int(st.st_size)
        chunks: List[bytes] = []
        remaining = max(0, int(max_bytes)) + 1
        while remaining > 0:
            chunk = os.read(fd, min(65536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
        truncated = len(raw) > max_bytes
        if truncated:
            raw = raw[:max_bytes]
        return raw.decode("utf-8", errors="replace"), truncated, total
    finally:
        os.close(fd)


def atomic_write_text(
    path: Union[str, Path],
    text: str,
    *,
    mode: int = 0o600,
    private_parent: bool = False,
    dir_mode: int = 0o700,
    reject_symlinks: bool = True,
    root: Optional[Union[str, Path]] = None,
) -> None:
    """Atomically write text using mkstemp + fchmod + fsync + replace, refusing symlinks."""
    p = Path(path).expanduser()
    if "\x00" in str(p):
        raise SecurityError("null byte in target path")
    if root is not None:
        p = resolve_within(root, p, reject_symlinks=reject_symlinks)
    if reject_symlinks and os.path.islink(str(p)):
        raise SecurityError(f"refusing to overwrite symlink: {p}")
    if private_parent:
        ensure_private_dir(p.parent, mode=dir_mode)
    else:
        if reject_symlinks and has_symlink_component(p.parent):
            raise SecurityError(f"refusing symlinked parent directory: {p.parent}")
        p.parent.mkdir(parents=True, exist_ok=True)

    fd, tmp_name = tempfile.mkstemp(prefix=f".{p.name}.", suffix=".tmp", dir=str(p.parent))
    try:
        os.fchmod(fd, mode)
        fh = os.fdopen(fd, "w", encoding="utf-8")
        fd = -1
        with fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, str(p))
    except Exception:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def atomic_write_json(
    path: Union[str, Path],
    data: Any,
    *,
    mode: int = 0o600,
    indent: Optional[int] = 2,
    sort_keys: bool = False,
    private_parent: bool = False,
    reject_symlinks: bool = True,
    root: Optional[Union[str, Path]] = None,
) -> None:
    """Serialize data as formatted JSON and persist atomically."""
    payload = json.dumps(data, indent=indent, sort_keys=sort_keys) + "\n"
    atomic_write_text(
        path,
        payload,
        mode=mode,
        private_parent=private_parent,
        reject_symlinks=reject_symlinks,
        root=root,
    )


def append_jsonl_locked(
    path: Union[str, Path],
    entry: Dict[str, Any],
    *,
    mode: int = 0o600,
    private_parent: bool = True,
) -> None:
    """Append one compact JSON object atomically under cross-process flock."""
    p = Path(path).expanduser()
    if os.path.islink(str(p)):
        raise SecurityError(f"refusing symlinked log file: {p}")
    if private_parent:
        ensure_private_dir(p.parent, mode=0o700)
    else:
        p.parent.mkdir(parents=True, exist_ok=True)
    line = (json.dumps(entry, separators=(",", ":")) + "\n").encode("utf-8")
    with file_lock(p):
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | _SAFE_O_NOFOLLOW
        fd = os.open(str(p), flags, mode)
        try:
            st = os.fstat(fd)
            if stat.S_IMODE(st.st_mode) & 0o077:
                os.fchmod(fd, mode)
            os.write(fd, line)
            os.fsync(fd)
        finally:
            os.close(fd)


def sanitize_terminal_text(text: Any, *, allow_newlines: bool = True) -> str:
    """Strip ANSI/OSC escape sequences and C0/C1 control characters for safe TTY output."""
    if text is None:
        return ""
    cleaned = _ANSI_ESC_RE.sub("", str(text))
    cleaned = cleaned.replace("\t", " ")
    if allow_newlines:
        cleaned = cleaned.replace("\r\n", "\n").replace("\r", "\n")
        return _CTRL_KEEP_NL_RE.sub("", cleaned)
    return _CTRL_ALL_RE.sub(" ", cleaned)


def redact_secrets(
    text: Any,
    *,
    redact_paths: bool = False,
    redact_emails: bool = False,
    redact_high_entropy: bool = False,
) -> str:
    """Redact credentials, tokens, private keys, auth headers, and optional PII/paths."""
    if text is None:
        return ""
    s = str(text)
    if not s:
        return ""
    low = s.lower()
    if "PRIVATE KEY" in s:
        s = _PEM_RE.sub("<redacted>", s)
    if "://" in s:
        s = _WEBHOOK_RE.sub("<redacted>", s)
        if "@" in s:
            s = _CRED_URI_RE.sub(r"\1<redacted>@", s)
    elif "@" in s and ":" in s:
        s = _SCHEMELESS_CRED_RE.sub(r"\1:<redacted>@\3", s)
    s = _PREF_SECRET_RE.sub("<redacted>", s)

    def _auth_repl(m: re.Match) -> str:
        q_k, hdr, q_v, val = m.group(1), m.group(2), m.group(3), m.group(4)
        if "<redacted>" in val:
            return m.group(0)
        return f"{q_k}{hdr}{q_k}: {q_v}<redacted>{q_v}"

    if ":" in s and ("authorization" in low or "x-omnicli-key" in low):
        s = _AUTH_HDR_RE.sub(_auth_repl, s)
    if "bearer" in low or "basic" in low:
        s = _BEARER_RE.sub(r"\1 <redacted>", s)

    def _kv_repl(m: re.Match) -> str:
        quote_k, key_name, sep, val = m.group(1), m.group(2), m.group(3), m.group(4)
        key_part = f"{quote_k}{key_name}{quote_k}"
        if "<redacted>" in val:
            return m.group(0)
        if val.startswith('"') and val.endswith('"'):
            return f'{key_part}{sep}"<redacted>"'
        if val.startswith("'") and val.endswith("'"):
            return f"{key_part}{sep}'<redacted>'"
        return f"{key_part}{sep}<redacted>"

    if ("=" in s or ":" in s) and any(tok in low for tok in _KV_HINT_TOKENS):
        s = _KV_SECRET_RE.sub(_kv_repl, s)

    def _cli_repl(m: re.Match) -> str:
        val = m.group(3)
        if "<redacted>" in val:
            return m.group(0)
        if val.startswith('"') and val.endswith('"'):
            return f'{m.group(1)}{m.group(2)}"<redacted>"'
        if val.startswith("'") and val.endswith("'"):
            return f"{m.group(1)}{m.group(2)}'<redacted>'"
        return f"{m.group(1)}{m.group(2)}<redacted>"

    if "--" in s and any(tok in low for tok in _CLI_FLAG_HINT_TOKENS):
        s = _CLI_FLAG_SECRET_RE.sub(_cli_repl, s)
    if redact_paths:
        if "/" in s or "\\" in s:
            s = _POSIX_PATH_RE.sub("<path>", s)
        if "~/" in s:
            s = _TILDE_PATH_RE.sub("<path>", s)
    if redact_emails and "@" in s:
        s = _EMAIL_RE.sub("<email>", s)
    if redact_high_entropy:
        s = _HIGH_ENTROPY_RE.sub("<redacted>", s)
    return s


_SENSITIVE_DICT_KEY_RE = re.compile(
    r"(?i)(?:api[_-]?key|access[_-]?key|access[_-]?token|api[_-]?token|id[_-]?token|"
    r"bot[_-]?token|private[_-]?token|secret|auth[_-]?token|refresh[_-]?token|"
    r"private[_-]?key|signing[_-]?key|password|passwd|credential|authorization|proxy-authorization|x-omnicli-key)$"
)


def redact_structure(
    obj: Any,
    *,
    redact_paths: bool = False,
    redact_emails: bool = False,
    redact_high_entropy: bool = False,
) -> Any:
    """Recursively apply redact_secrets() across strings in dicts, lists, and tuples."""
    if isinstance(obj, str):
        return redact_secrets(
            obj,
            redact_paths=redact_paths,
            redact_emails=redact_emails,
            redact_high_entropy=redact_high_entropy,
        )
    if isinstance(obj, list):
        return [
            redact_structure(
                item,
                redact_paths=redact_paths,
                redact_emails=redact_emails,
                redact_high_entropy=redact_high_entropy,
            )
            for item in obj
        ]
    if isinstance(obj, tuple):
        return tuple(
            redact_structure(
                item,
                redact_paths=redact_paths,
                redact_emails=redact_emails,
                redact_high_entropy=redact_high_entropy,
            )
            for item in obj
        )
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if isinstance(k, str) and isinstance(v, str) and v and _SENSITIVE_DICT_KEY_RE.search(k):
                out[k] = "<redacted>"
            else:
                out[k] = redact_structure(
                    v,
                    redact_paths=redact_paths,
                    redact_emails=redact_emails,
                    redact_high_entropy=redact_high_entropy,
                )
        return out
    return obj


def _strip_proxy_credentials(url: str) -> str:
    s = str(url or "").strip()
    if not s:
        return ""
    schemeless = "://" not in s and "@" in s
    candidate = f"http://{s}" if schemeless else s
    try:
        parsed = urllib.parse.urlsplit(candidate)
        port = parsed.port
    except ValueError:
        return ""
    if parsed.username is None and parsed.password is None:
        return s
    host = parsed.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = f"{host}:{port}" if port else host
    if schemeless:
        return netloc + (parsed.path if parsed.path not in ("", "/") else "")
    return urllib.parse.urlunsplit((parsed.scheme, netloc, parsed.path, parsed.query, parsed.fragment))


def _sanitize_path_env(path_val: str) -> str:
    parts = [p for p in str(path_val).split(os.pathsep) if p and p.startswith("/") and ".." not in Path(p).parts]
    return os.pathsep.join(parts)


def is_dangerous_env_var(name: str) -> bool:
    """Return True if an environment variable name can hijack execution or leak internals."""
    upper = str(name or "").upper()
    return upper in DANGEROUS_ENV_VARS or upper.startswith(_DANGEROUS_ENV_PREFIXES)


def validate_env_passthrough(names: Iterable[str]) -> Tuple[List[str], List[str]]:
    """Split env passthrough list into (safe_names, rejected_names)."""
    safe: List[str] = []
    rejected: List[str] = []
    for raw in names or ():
        name = str(raw or "").strip()
        if not name or "=" in name or "\x00" in name:
            rejected.append(str(raw))
            continue
        upper = name.upper()
        if is_dangerous_env_var(name) or upper.startswith("OMNICLI_") or upper in _DISALLOWED_OVERRIDE_ENV_VARS:
            rejected.append(name)
            continue
        safe.append(name)
    return safe, rejected


def filtered_env(
    *,
    extra_names: Iterable[str] = (),
    extra_prefixes: Iterable[str] = (),
    passthrough: Iterable[str] = (),
    strip: Iterable[str] = (),
    allow_fake_env: bool = True,
) -> Dict[str, str]:
    """Return an allowlisted child environment with linker/interpreter/secret guards."""
    allowed_exact: Set[str] = set(_BASE_ALLOWED_ENV) | set(extra_names or ())
    safe_pt, _ = validate_env_passthrough(passthrough)
    allowed_exact.update(safe_pt)
    prefixes: Tuple[str, ...] = ("LC_",) + tuple(extra_prefixes or ())
    strip_set: Set[str] = set(strip or ())

    env: Dict[str, str] = {}
    for k, v in os.environ.items():
        if k in strip_set:
            continue
        if is_dangerous_env_var(k):
            continue
        if k.upper().startswith("OMNICLI_"):
            if not (allow_fake_env and k.upper().startswith("OMNICLI_FAKE_")):
                continue
            env[k] = v
            continue
        if k in allowed_exact or k.startswith(prefixes):
            if k in _PROXY_ENV_NAMES:
                cleaned = _strip_proxy_credentials(v)
                if cleaned:
                    env[k] = cleaned
            elif k == "PATH":
                cleaned_path = _sanitize_path_env(v)
                if cleaned_path:
                    env[k] = cleaned_path
            else:
                env[k] = v
    env["NO_COLOR"] = "1"
    return env


def _git_subcommand_index(arg_list: List[str]) -> Optional[int]:
    i = 0
    n = len(arg_list)
    while i < n:
        tok = arg_list[i]
        if tok in ("-c", "-C", "--git-dir", "--work-tree", "--namespace"):
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        return i
    return None


def safe_git_argv(*args: str, allow_hooks: bool = False, extra_configs: Iterable[str] = ()) -> List[str]:
    """Build git argv neutralized against malicious repo configs, external diffs, and hooks."""
    argv = [
        "git",
        "-c", "protocol.file.allow=never",
        "-c", "protocol.ext.allow=never",
    ]
    if not allow_hooks:
        argv.extend([
            "-c", "core.hooksPath=/dev/null",
            "-c", "core.fsmonitor=false",
            "-c", "credential.helper=",
        ])
    for cfg in extra_configs:
        argv.extend(["-c", cfg])
    arg_list = list(args)
    if not allow_hooks:
        sub_idx = _git_subcommand_index(arg_list)
        if sub_idx is not None and arg_list[sub_idx] in ("diff", "show", "log"):
            inserts: List[str] = []
            if "--no-ext-diff" not in arg_list:
                inserts.append("--no-ext-diff")
            if "--no-textconv" not in arg_list:
                inserts.append("--no-textconv")
            if inserts:
                arg_list[sub_idx + 1 : sub_idx + 1] = inserts
    argv.extend(arg_list)
    return argv


def safe_git_env(*, allow_fake_env: bool = False) -> Dict[str, str]:
    """Restricted child environment for invoking host git safely."""
    env = filtered_env(
        extra_names=(
            "GIT_AUTHOR_NAME",
            "GIT_AUTHOR_EMAIL",
            "GIT_COMMITTER_NAME",
            "GIT_COMMITTER_EMAIL",
            "SSH_AUTH_SOCK",
        ),
        allow_fake_env=allow_fake_env,
    )
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    return env


_ALLOWED_AGENT_OVERRIDE_KEYS: frozenset = frozenset({
    "name", "vendor", "bin", "strengths", "readonly", "edit", "base_args", "args",
    "model_args", "effort_args", "effort_levels", "add_dir_args", "image_args",
    "sees_images", "options_before_prompt", "env_passthrough", "install",
    "install_hint", "login_hint", "cost_per_call", "disabled",
})


def _adapter_flag_violation(tokens: List[str]) -> Optional[str]:
    low_tokens = [tok.lower() for tok in tokens]
    for idx, low in enumerate(low_tokens):
        if any(bad in low for bad in DANGEROUS_ADAPTER_FLAGS):
            return tokens[idx]
        if "--mode=yolo" in low or "--permission-mode=bypasspermissions" in low or "--permission-mode=dontask" in low:
            return tokens[idx]
        if idx + 1 < len(low_tokens):
            nxt = low_tokens[idx + 1]
            if low == "--mode" and nxt == "yolo":
                return f"{tokens[idx]} {tokens[idx + 1]}"
            if low == "--permission-mode" and nxt in ("bypasspermissions", "dontask"):
                return f"{tokens[idx]} {tokens[idx + 1]}"
            if low in ("--allowedtools", "--allowed-tools") and (nxt == "*" or "bash(*)" in nxt or nxt == "bash"):
                return f"{tokens[idx]} {tokens[idx + 1]}"
    return None


def validate_agent_override(name: str, override: Any) -> Tuple[Optional[Dict[str, Any]], List[str]]:
    """Validate one override entry from ~/.omnicli/agents.json. Fail closed on unsafe overrides."""
    warnings: List[str] = []
    try:
        validate_safe_id(name, label="agent name")
    except SecurityError as ex:
        return None, [f"agent override {name!r} rejected: {ex}"]
    if not isinstance(override, dict):
        return None, [f"agent override {name!r} ignored: expected JSON object"]

    cleaned: Dict[str, Any] = {}
    for k, v in override.items():
        if not isinstance(k, str) or k.startswith("_") or k not in _ALLOWED_AGENT_OVERRIDE_KEYS:
            warnings.append(f"agent {name!r}: stripped unsupported override key {k!r}")
            continue
        cleaned[k] = v

    # Check bin
    if "bin" in cleaned:
        bin_val = cleaned["bin"]
        if (
            not isinstance(bin_val, str)
            or not bin_val.strip()
            or bin_val.strip() in (".", "..")
            or any(c.isspace() or ord(c) < 32 for c in bin_val)
        ):
            return None, [f"agent override {name!r} rejected: unsafe 'bin' {bin_val!r}"]

    if "effort_levels" in cleaned:
        levels = cleaned["effort_levels"]
        if not isinstance(levels, list) or not all(isinstance(x, str) and SAFE_EFFORT_RE.fullmatch(x.strip()) for x in levels):
            return None, [f"agent override {name!r} rejected: 'effort_levels' must be a list of valid effort tier names"]

    # Reject permission-bypass flags across every flag/argument template list
    for key in (
        "readonly", "edit", "base_args", "args",
        "model_args", "effort_args", "add_dir_args", "image_args",
    ):
        if key in cleaned:
            val = cleaned[key]
            if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
                return None, [f"agent override {name!r} rejected: {key!r} must be a list of strings"]
            bad_tok = _adapter_flag_violation(val)
            if bad_tok:
                return None, [f"agent override {name!r} rejected: forbidden permission-bypass flag {bad_tok!r}"]

    # Filter env_passthrough against linker/interpreter hijacking
    if "env_passthrough" in cleaned:
        pt = cleaned["env_passthrough"]
        if not isinstance(pt, list):
            return None, [f"agent override {name!r} rejected: 'env_passthrough' must be a list"]
        safe_pt, rejected_pt = validate_env_passthrough(pt)
        if rejected_pt:
            warnings.append(f"agent {name!r}: blocked unsafe env_passthrough vars: {', '.join(rejected_pt)}")
        cleaned["env_passthrough"] = safe_pt

    return cleaned, warnings


def validate_loaded_state(state: Any, project_dir: Union[str, Path]) -> Tuple[Dict[str, Any], List[str]]:
    """Sanitize persisted team state loaded from disk before orchestrating on it."""
    if not isinstance(state, dict):
        raise SecurityError("state root must be a JSON object")
    warnings: List[str] = []
    out = dict(state)
    proj = Path(os.path.realpath(str(Path(project_dir).expanduser())))
    wt_root = proj / ".omnicli" / "team" / "worktrees"

    raw_tasks = out.get("tasks")
    if raw_tasks is not None:
        if not isinstance(raw_tasks, list):
            raise SecurityError("state 'tasks' must be a list")
        seen_ids: Set[str] = set()
        clean_tasks: List[Dict[str, Any]] = []
        for idx, item in enumerate(raw_tasks):
            if not isinstance(item, dict):
                warnings.append(f"dropped non-object task at index {idx}")
                continue
            t = dict(item)
            raw_id = str(t.get("id") or f"task-{idx + 1}")
            try:
                tid = validate_safe_id(raw_id, "task id")
            except SecurityError:
                tid = sanitize_id_token(raw_id, fallback=f"task-{idx + 1}")
                warnings.append(f"sanitized unsafe task id {raw_id!r} -> {tid!r}")
            while tid in seen_ids:
                tid = f"{tid[:58]}-{idx + 1}"
            seen_ids.add(tid)
            t["id"] = tid

            owns = t.get("owns") or []
            if isinstance(owns, str):
                owns = [owns]
            safe_owns: List[str] = []
            if isinstance(owns, list):
                for p in owns:
                    norm = _sanitize_rel_scope_path(p)
                    if norm is None:
                        warnings.append(f"dropped unsafe scope path {p!r} from task {tid!r}")
                        continue
                    safe_owns.append(norm)
            t["owns"] = safe_owns

            ws = str(t.get("workspace") or "")
            if ws:
                if not is_within(wt_root, ws, reject_symlinks=True):
                    warnings.append(f"cleared unsafe workspace path {ws!r} on task {tid!r}")
                    t["workspace"] = ""
            clean_tasks.append(t)
        out["tasks"] = clean_tasks

    raw_protected = out.get("protected_paths")
    if isinstance(raw_protected, list):
        safe_prot: List[str] = []
        for p in raw_protected:
            norm = _sanitize_rel_scope_path(p)
            if norm is None:
                warnings.append(f"dropped unsafe protected_path {p!r}")
                continue
            safe_prot.append(norm)
        out["protected_paths"] = safe_prot

    return out, warnings


def _sanitize_rel_scope_path(p: Any) -> Optional[str]:
    norm = str(p or "").replace("\\", "/").strip()
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.rstrip("/")
    if not norm or "\x00" in norm or norm.startswith(("/", "~")):
        return None
    parts = Path(norm).parts
    if ".." in parts or (parts and parts[0] in {".git", ".omnicli"}):
        return None
    return norm
