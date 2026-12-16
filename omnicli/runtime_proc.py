"""Unified Python 3.9 stdlib subprocess, pipeline, and cancellation engine.

Resolves REL-01 (pre-timeout blocking reads, stdout/stderr pipe deadlocks,
orphan descendants) and REL-04 (pipeline masking upstream failures and inverted
timeouts) using non-blocking selectors, monotonic deadlines, self-pipe
cancellation, and race-free process-group reaping.
"""

import codecs
from dataclasses import dataclass
import os
import selectors
import shutil
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple
from weakref import WeakKeyDictionary


DEFAULT_MAX_OUTPUT_BYTES = 2_000_000
_PROC_LOCKS_GUARD = threading.Lock()
_PROC_LOCKS: "WeakKeyDictionary[subprocess.Popen, threading.Lock]" = WeakKeyDictionary()


def _proc_lock(proc: subprocess.Popen) -> threading.Lock:
    with _PROC_LOCKS_GUARD:
        lock = _PROC_LOCKS.get(proc)
        if lock is None:
            lock = threading.Lock()
            _PROC_LOCKS[proc] = lock
        return lock


class CancelToken:
    """Thread-safe cooperative cancellation token with a self-pipe wakeup FD."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cancelled = False
        self._closed = False
        self._event = threading.Event()
        self._r_fd: Optional[int] = None
        self._w_fd: Optional[int] = None
        r_fd = w_fd = None
        try:
            r_fd, w_fd = os.pipe()
            os.set_blocking(r_fd, False)
            os.set_blocking(w_fd, False)
            self._r_fd = r_fd
            self._w_fd = w_fd
        except OSError:
            for fd in (r_fd, w_fd):
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
            self._r_fd = None
            self._w_fd = None

    @property
    def cancelled(self) -> bool:
        with self._lock:
            return self._cancelled

    @property
    def wakeup_fd(self) -> Optional[int]:
        with self._lock:
            return None if self._closed else self._r_fd

    def cancel(self) -> None:
        with self._lock:
            if self._cancelled:
                return
            self._cancelled = True
            self._event.set()
            if not self._closed and self._w_fd is not None:
                try:
                    os.write(self._w_fd, b"\x01")
                except OSError:
                    pass

    def wait(self, timeout: Optional[float] = None) -> bool:
        return self._event.wait(timeout=timeout)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            r_fd, self._r_fd = self._r_fd, None
            w_fd, self._w_fd = self._w_fd, None
        for fd in (r_fd, w_fd):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass

    def __enter__(self) -> "CancelToken":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()


@dataclass
class ProcResult:
    """Captured result from a monitored subprocess or pipeline execution."""

    exit_code: int
    stdout: str
    stderr: str
    duration_sec: float
    timed_out: bool = False
    cancelled: bool = False
    truncated: bool = False
    error: str = ""


@dataclass
class PipelineSegmentSpec:
    """One execution segment within a verified shell-free OS pipeline."""

    argv: List[str]
    out_null: bool = False
    err_null: bool = False
    err_to_out: bool = False


_HAS_WAITID = (
    hasattr(os, "waitid")
    and hasattr(os, "P_PID")
    and hasattr(os, "WEXITED")
    and hasattr(os, "WNOWAIT")
)


def terminate_process_group(
    proc: subprocess.Popen,
    grace: float = 1.5,
    *,
    force_kill: bool = False,
) -> None:
    """Terminate an entire POSIX session/process group cleanly without PID-reuse races.

    Serialized per Popen instance via `_proc_lock(proc)`. Never invokes os.killpg
    after proc.wait() has reaped the leader PID (since reaping returns the PID to
    the OS free pool). While un-reaped, the zombie leader pins the PID/PGID.
    """
    pid = getattr(proc, "pid", None)
    if pid is None or pid <= 0:
        return

    with _proc_lock(proc):
        if getattr(proc, "returncode", None) is not None:
            return

        reaped = False
        if not force_kill:
            try:
                os.killpg(pid, signal.SIGTERM)
            except OSError:
                try:
                    proc.terminate()
                except OSError:
                    pass
            if grace > 0:
                if _HAS_WAITID:
                    term_deadline = time.monotonic() + grace
                    while time.monotonic() < term_deadline:
                        try:
                            info = os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
                            if info is not None:
                                break
                        except OSError as ex:
                            if getattr(ex, "errno", None) == 10:  # ECHILD: already reaped externally
                                reaped = True
                            break
                        time.sleep(min(0.05, max(0.005, term_deadline - time.monotonic())))
                else:
                    try:
                        proc.wait(timeout=grace)
                        reaped = True
                    except subprocess.TimeoutExpired:
                        reaped = False

        if not reaped and getattr(proc, "returncode", None) is None:
            try:
                os.killpg(pid, signal.SIGKILL)
            except OSError:
                try:
                    proc.kill()
                except OSError:
                    pass
        if not reaped and getattr(proc, "returncode", None) is None:
            try:
                proc.wait(timeout=1.5)
            except (subprocess.TimeoutExpired, OSError):
                pass


class _StreamState:
    """Incremental UTF-8 decoder + line emitter + bounded capture for one FD."""

    def __init__(
        self,
        tag: str,
        stream,
        max_bytes: int,
        on_line: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.tag = tag
        self.stream = stream
        self.fd = stream.fileno()
        os.set_blocking(self.fd, False)
        self.decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self.chunks: List[str] = []
        self.stored_bytes = 0
        self.max_bytes = max_bytes
        self.truncated = False
        self.on_line = on_line
        self.line_buf = ""
        self.eof = False

    def feed(self, raw: bytes) -> None:
        if not raw:
            self.flush()
            self.eof = True
            return
        text = self.decoder.decode(raw, final=False)
        if text:
            self._append_text(text)
            if self.on_line is not None:
                self._emit_lines(text, final=False)

    def flush(self) -> None:
        tail = self.decoder.decode(b"", final=True)
        if tail:
            self._append_text(tail)
        if self.on_line is not None:
            self._emit_lines(tail, final=True)

    def _append_text(self, text: str) -> None:
        if self.stored_bytes >= self.max_bytes:
            self.truncated = True
            return
        encoded = text.encode("utf-8", errors="replace")
        remaining = self.max_bytes - self.stored_bytes
        if len(encoded) <= remaining:
            self.chunks.append(text)
            self.stored_bytes += len(encoded)
        else:
            snippet = encoded[:remaining].decode("utf-8", errors="ignore")
            if snippet:
                self.chunks.append(snippet)
            self.stored_bytes = self.max_bytes
            self.truncated = True

    def _emit_lines(self, text: str, final: bool) -> None:
        if text:
            self.line_buf += text
        while "\n" in self.line_buf:
            line, self.line_buf = self.line_buf.split("\n", 1)
            try:
                self.on_line(line.rstrip("\r"))
            except Exception:
                pass
        if len(self.line_buf) > self.max_bytes:
            rem = self.line_buf[: self.max_bytes].rstrip("\r")
            self.line_buf = ""
            if rem:
                try:
                    self.on_line(rem)
                except Exception:
                    pass
        if final and self.line_buf:
            rem = self.line_buf.rstrip("\r")
            self.line_buf = ""
            if rem:
                try:
                    self.on_line(rem)
                except Exception:
                    pass

    def text(self) -> str:
        return "".join(self.chunks)


def _close_quietly(obj) -> None:
    if obj is None:
        return
    try:
        obj.close()
    except OSError:
        pass


def _drain_fd_nb(
    state: _StreamState,
    sel: selectors.BaseSelector,
    *,
    deadline: Optional[float] = None,
    cancel_token: Optional[CancelToken] = None,
    max_chunks: int = 64,
) -> None:
    for _ in range(max_chunks):
        if cancel_token is not None and cancel_token.cancelled:
            return
        if deadline is not None and time.monotonic() >= deadline:
            return
        try:
            chunk = os.read(state.fd, 65536)
        except BlockingIOError:
            return
        except OSError:
            chunk = b""
        if not chunk:
            state.flush()
            state.eof = True
            try:
                sel.unregister(state.fd)
            except (KeyError, ValueError):
                pass
            return
        state.feed(chunk)


def run_monitored(
    argv: Sequence[str],
    *,
    cwd: Path,
    env: Dict[str, str],
    timeout: Optional[float] = None,
    cancel_token: Optional[CancelToken] = None,
    on_stdout_line: Optional[Callable[[str], None]] = None,
    on_stderr_line: Optional[Callable[[str], None]] = None,
    max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
    capture_stderr: bool = True,
    register_proc: Optional[Callable[[subprocess.Popen], None]] = None,
    unregister_proc: Optional[Callable[[subprocess.Popen], None]] = None,
    grace: float = 1.5,
) -> ProcResult:
    """Spawn argv in a new session, drain stdout+stderr concurrently, and enforce monotonic timeout."""
    start = time.monotonic()
    if cancel_token is not None and cancel_token.cancelled:
        return ProcResult(130, "", "Cancelled", 0.0, cancelled=True)
    deadline = (start + timeout) if timeout is not None else None
    try:
        proc = subprocess.Popen(
            list(argv),
            cwd=str(cwd),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE if capture_stderr else subprocess.DEVNULL,
            text=False,
            close_fds=True,
            start_new_session=True,
        )
    except Exception as ex:
        return ProcResult(126, "", str(ex), time.monotonic() - start, error=f"failed to start: {ex}")

    registered = False
    def _unregister_once() -> None:
        nonlocal registered
        if registered and unregister_proc is not None:
            try:
                unregister_proc(proc)
            except Exception:
                pass
            registered = False

    def _reap_step(wait_cap: float) -> bool:
        with _proc_lock(proc):
            if getattr(proc, "returncode", None) is not None:
                return True
            try:
                proc.wait(timeout=max(0.005, min(0.025, wait_cap)))
                return True
            except subprocess.TimeoutExpired:
                return False

    sel = None
    streams: Dict[int, _StreamState] = {}
    timed_out = False
    cancelled = False
    try:
        if register_proc is not None:
            try:
                register_proc(proc)
                registered = True
            except Exception:
                pass
        sel = selectors.DefaultSelector()
        if proc.stdout is not None:
            st_out = _StreamState("stdout", proc.stdout, max_output_bytes, on_line=on_stdout_line)
            sel.register(st_out.fd, selectors.EVENT_READ, data="stdout")
            streams[st_out.fd] = st_out
        if capture_stderr and proc.stderr is not None:
            st_err = _StreamState("stderr", proc.stderr, max_output_bytes, on_line=on_stderr_line)
            sel.register(st_err.fd, selectors.EVENT_READ, data="stderr")
            streams[st_err.fd] = st_err

        wake_fd = cancel_token.wakeup_fd if cancel_token is not None else None
        if wake_fd is not None:
            try:
                sel.register(wake_fd, selectors.EVENT_READ, data="cancel")
            except (KeyError, ValueError, OSError):
                wake_fd = None

        post_exit_deadline: Optional[float] = None
        while any(not s.eof for s in streams.values()):
            if cancel_token is not None and cancel_token.cancelled:
                cancelled = True
                _unregister_once()
                terminate_process_group(proc, grace=grace, force_kill=True)
                break
            now = time.monotonic()
            if deadline is not None:
                remaining = deadline - now
                if remaining <= 0:
                    timed_out = True
                    _unregister_once()
                    terminate_process_group(proc, grace=grace, force_kill=True)
                    break
                wait_slice = min(0.25, remaining)
            else:
                wait_slice = 0.25

            if post_exit_deadline is None:
                with _proc_lock(proc):
                    exited = getattr(proc, "returncode", None) is not None or proc.poll() is not None
                if exited:
                    post_exit_deadline = now + 0.15
            if post_exit_deadline is not None:
                rem_post = post_exit_deadline - now
                if rem_post <= 0:
                    break
                wait_slice = min(wait_slice, rem_post)

            try:
                events = sel.select(timeout=wait_slice)
            except (OSError, ValueError):
                events = []
            for key, _mask in events:
                if key.data == "cancel":
                    # Leave byte in shared self-pipe so sibling waiters also wake immediately
                    cancelled = True
                    try:
                        sel.unregister(key.fd)
                    except (KeyError, ValueError):
                        pass
                    _unregister_once()
                    terminate_process_group(proc, grace=grace, force_kill=True)
                    break
                st = streams.get(key.fd)
                if st is not None:
                    _drain_fd_nb(st, sel, deadline=deadline, cancel_token=cancel_token)
            if cancelled:
                break

        # Unregister BEFORE calling proc.wait() so kill_all never snapshots a reaping/reaped PID
        _unregister_once()

        if not timed_out and not cancelled:
            if deadline is not None:
                while getattr(proc, "returncode", None) is None:
                    if cancel_token is not None and cancel_token.cancelled:
                        cancelled = True
                        terminate_process_group(proc, grace=grace, force_kill=True)
                        break
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        timed_out = True
                        terminate_process_group(proc, grace=grace, force_kill=True)
                        break
                    if _reap_step(rem):
                        break
            else:
                while getattr(proc, "returncode", None) is None:
                    if cancel_token is not None and cancel_token.cancelled:
                        cancelled = True
                        terminate_process_group(proc, grace=grace, force_kill=True)
                        break
                    if _reap_step(0.025):
                        break

        # Flush any final buffered bytes cleanly with bounded loop
        if sel is not None:
            for st in streams.values():
                if not st.eof:
                    _drain_fd_nb(st, sel, deadline=time.monotonic() + 0.05, cancel_token=cancel_token, max_chunks=4)
                    if not st.eof:
                        st.flush()
    finally:
        if sel is not None:
            _close_quietly(sel)
        _close_quietly(proc.stdout)
        _close_quietly(proc.stderr)
        _unregister_once()
        if getattr(proc, "returncode", None) is None:
            terminate_process_group(proc, grace=0.5, force_kill=True)

    duration = time.monotonic() - start
    rc = proc.returncode if proc.returncode is not None else (130 if cancelled else 124)
    if cancelled and rc == 0:
        rc = 130
    if timed_out:
        rc = 124
    stdout_text = next((s.text() for s in streams.values() if s.tag == "stdout"), "")
    stderr_text = next((s.text() for s in streams.values() if s.tag == "stderr"), "")
    truncated = any(s.truncated for s in streams.values())
    return ProcResult(
        exit_code=rc,
        stdout=stdout_text,
        stderr=stderr_text,
        duration_sec=duration,
        timed_out=timed_out,
        cancelled=cancelled,
        truncated=truncated,
    )


def _is_sigpipe_code(code: Optional[int]) -> bool:
    return code in (-signal.SIGPIPE, 128 + signal.SIGPIPE)


def _pipefail_exit_code(codes: Sequence[Optional[int]]) -> int:
    """Return rightmost non-zero segment status (ignoring upstream SIGPIPE when downstream closed)."""
    clean = [int(c) if c is not None else 1 for c in codes]
    if not clean:
        return 1
    if len(clean) == 1:
        return clean[0]
    downstream_zero = False
    for rc in reversed(clean):
        if rc == 0:
            downstream_zero = True
            continue
        if _is_sigpipe_code(rc) and downstream_zero:
            continue
        return rc
    return 0


def run_pipeline_monitored(
    segments: Sequence[PipelineSegmentSpec],
    *,
    cwd: Path,
    env: Dict[str, str],
    timeout: float = 600.0,
    cancel_token: Optional[CancelToken] = None,
    max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
    resolve_executable: Optional[Callable[[str], Optional[str]]] = None,
    prefix: Optional[Sequence[str]] = None,
) -> ProcResult:
    """Execute a validated multi-segment pipeline without a shell, enforcing pipefail and monotonic deadline."""
    start = time.monotonic()
    if cancel_token is not None and cancel_token.cancelled:
        return ProcResult(130, "", "verify command cancelled", 0.0, cancelled=True)
    if timeout <= 0:
        return ProcResult(124, "", "verify command timed out", 0.0, timed_out=True)
    deadline = start + float(timeout)
    if not segments:
        return ProcResult(1, "", "empty pipeline", 0.0)

    procs: List[subprocess.Popen] = []
    sel = selectors.DefaultSelector()
    streams: Dict[int, _StreamState] = {}
    prev_stdout = subprocess.DEVNULL
    search_path = (env or {}).get("PATH")
    timed_out = False
    cancelled = False

    try:
        for idx, seg in enumerate(segments):
            prog = seg.argv[0]
            if resolve_executable is not None:
                exe = resolve_executable(prog)
            else:
                exe = shutil.which(prog, path=search_path)
            if not exe:
                for p in procs:
                    terminate_process_group(p, grace=0.5, force_kill=True)
                return ProcResult(127, "", f"{prog}: command not found", time.monotonic() - start)

            is_last = idx == len(segments) - 1
            out_target = subprocess.DEVNULL if seg.out_null else subprocess.PIPE

            if seg.err_null:
                err_target = subprocess.DEVNULL
            elif seg.err_to_out:
                err_target = subprocess.STDOUT
            else:
                err_target = subprocess.PIPE

            cmd = list(prefix or []) + [exe] + list(seg.argv[1:])
            proc = subprocess.Popen(
                cmd,
                cwd=str(cwd),
                env=env,
                stdin=prev_stdout,
                stdout=out_target,
                stderr=err_target,
                text=False,
                close_fds=True,
                start_new_session=True,
            )
            if hasattr(prev_stdout, "close"):
                _close_quietly(prev_stdout)
            procs.append(proc)

            if proc.stderr is not None:
                st_err = _StreamState(f"stderr-{idx}", proc.stderr, max_output_bytes)
                sel.register(st_err.fd, selectors.EVENT_READ)
                streams[st_err.fd] = st_err

            if is_last:
                prev_stdout = subprocess.DEVNULL
                if proc.stdout is not None:
                    st_out = _StreamState("stdout", proc.stdout, max_output_bytes)
                    sel.register(st_out.fd, selectors.EVENT_READ)
                    streams[st_out.fd] = st_out
            else:
                prev_stdout = proc.stdout if (not seg.out_null and proc.stdout is not None) else subprocess.DEVNULL

        wake_fd = cancel_token.wakeup_fd if cancel_token is not None else None
        if wake_fd is not None:
            try:
                sel.register(wake_fd, selectors.EVENT_READ, data="cancel")
            except (KeyError, ValueError, OSError):
                wake_fd = None

        post_exit_deadline: Optional[float] = None
        while any(not s.eof for s in streams.values()):
            if cancel_token is not None and cancel_token.cancelled:
                cancelled = True
                for p in procs:
                    terminate_process_group(p, grace=1.0, force_kill=True)
                break
            now = time.monotonic()
            remaining = deadline - now
            if remaining <= 0:
                timed_out = True
                for p in procs:
                    terminate_process_group(p, grace=1.0, force_kill=True)
                break
            wait_slice = min(0.25, remaining)
            if post_exit_deadline is None and procs and all(p.poll() is not None for p in procs):
                post_exit_deadline = now + 0.15
            if post_exit_deadline is not None:
                rem_post = post_exit_deadline - now
                if rem_post <= 0:
                    break
                wait_slice = min(wait_slice, rem_post)
            try:
                events = sel.select(timeout=wait_slice)
            except (OSError, ValueError):
                events = []
            for key, _mask in events:
                if key.data == "cancel":
                    cancelled = True
                    try:
                        sel.unregister(key.fd)
                    except (KeyError, ValueError):
                        pass
                    for p in procs:
                        terminate_process_group(p, grace=1.0, force_kill=True)
                    break
                st = streams.get(key.fd)
                if st is not None:
                    _drain_fd_nb(st, sel, deadline=deadline, cancel_token=cancel_token)
            if cancelled:
                break

        if not timed_out and not cancelled:
            for p in procs:
                while p.poll() is None:
                    if cancel_token is not None and cancel_token.cancelled:
                        cancelled = True
                        break
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        timed_out = True
                        break
                    try:
                        p.wait(timeout=min(0.25, rem))
                    except subprocess.TimeoutExpired:
                        continue
                if timed_out or cancelled:
                    for rem_p in procs:
                        terminate_process_group(rem_p, grace=1.0, force_kill=True)
                    break

        for st in streams.values():
            if not st.eof:
                _drain_fd_nb(st, sel, deadline=time.monotonic() + 0.05, cancel_token=cancel_token, max_chunks=4)
                if not st.eof:
                    st.flush()
    finally:
        sel.close()
        if hasattr(prev_stdout, "close"):
            _close_quietly(prev_stdout)
        for p in procs:
            _close_quietly(p.stdout)
            _close_quietly(p.stderr)
            if p.poll() is None:
                terminate_process_group(p, grace=0.5, force_kill=True)

    duration = time.monotonic() - start
    if timed_out:
        return ProcResult(124, "", "verify command timed out", duration, timed_out=True)
    if cancelled:
        return ProcResult(130, "", "verify command cancelled", duration, cancelled=True)

    stdout_text = "".join(s.text() for s in streams.values() if s.tag == "stdout")
    stderr_text = "".join(s.text() for s in streams.values() if s.tag != "stdout")
    exit_code = _pipefail_exit_code([p.returncode for p in procs])
    return ProcResult(
        exit_code=exit_code,
        stdout=stdout_text,
        stderr=stderr_text,
        duration_sec=duration,
        truncated=any(s.truncated for s in streams.values()),
    )
