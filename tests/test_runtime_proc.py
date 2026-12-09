"""M6 tests for runtime_proc CancelToken, process-group reaping, UTF-8 streams, and pipelines."""

from __future__ import annotations

import atexit
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

if "OMNICLI_HOME" not in os.environ:
    _INIT_HOME = tempfile.mkdtemp(prefix="omnicli-rp-init-")
    os.environ["OMNICLI_HOME"] = _INIT_HOME
    atexit.register(shutil.rmtree, _INIT_HOME, ignore_errors=True)

from omnicli import runtime_proc


class TestCancelTokenAndReaping(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="omnicli-m6-rp-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_cancel_token_pipe_oserror_fallback_and_idempotent_close(self):
        with mock.patch("omnicli.runtime_proc.os.pipe", side_effect=OSError("emfile")):
            tok = runtime_proc.CancelToken()
        self.assertIsNone(tok.wakeup_fd)
        self.assertFalse(tok.cancelled)

        # Even without wakeup_fd, polling loop observes cancellation promptly.
        def trigger():
            time.sleep(0.1)
            tok.cancel()

        t = threading.Thread(target=trigger)
        t.start()
        res = runtime_proc.run_monitored(
            [sys.executable, "-c", "import time; time.sleep(10)"],
            cwd=self.tmp,
            env=dict(os.environ),
            timeout=5.0,
            cancel_token=tok,
            grace=0.1,
        )
        t.join(timeout=2.0)
        self.assertTrue(res.cancelled)
        tok.close()
        tok.cancel()
        tok.close()
        self.assertIsNone(tok.wakeup_fd)

    def test_pre_cancelled_token_returns_130_immediately(self):
        with runtime_proc.CancelToken() as tok:
            tok.cancel()
            res = runtime_proc.run_monitored(
                [sys.executable, "-c", "print('never')"],
                cwd=self.tmp,
                env=dict(os.environ),
                cancel_token=tok,
            )
        self.assertTrue(res.cancelled)
        self.assertEqual(res.exit_code, 130)

    def test_terminate_process_group_guards_and_non_waitid_branch(self):
        runtime_proc.terminate_process_group(mock.Mock(pid=None))
        runtime_proc.terminate_process_group(mock.Mock(pid=-1))

        # Test Linux-style waitid=False clean exit on SIGTERM without escalating to SIGKILL
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(10)"],
            cwd=str(self.tmp),
            start_new_session=True,
        )
        with mock.patch("omnicli.runtime_proc._HAS_WAITID", False):
            runtime_proc.terminate_process_group(proc, grace=1.0, force_kill=False)
        self.assertIsNotNone(proc.returncode)

        # Child ignoring SIGTERM confirms readiness via stdout before SIGTERM->SIGKILL test
        stubborn = subprocess.Popen(
            [sys.executable, "-c",
             "import signal, sys, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
             "sys.stdout.write('ready\\n'); sys.stdout.flush(); time.sleep(10)"],
            cwd=str(self.tmp),
            stdout=subprocess.PIPE,
            start_new_session=True,
        )
        try:
            self.assertEqual(stubborn.stdout.readline(), b"ready\n")
            stubborn.stdout.close()
            with mock.patch("omnicli.runtime_proc._HAS_WAITID", False):
                runtime_proc.terminate_process_group(stubborn, grace=0.05, force_kill=False)
            self.assertIsNotNone(stubborn.returncode)
            self.assertEqual(stubborn.returncode, -signal.SIGKILL)
        finally:
            if stubborn.stdout and not stubborn.stdout.closed:
                stubborn.stdout.close()
            if stubborn.poll() is None:
                stubborn.kill()
                stubborn.wait(timeout=1.0)

        # Mock Linux os.waitid/P_PID/WEXITED/WNOWAIT loop cleanly (macOS Py 3.9 omits WNOWAIT)
        linux_proc = mock.Mock(pid=424242, returncode=None)
        wait_seq = [None, mock.Mock()]
        with mock.patch("omnicli.runtime_proc._HAS_WAITID", True), \
             mock.patch("omnicli.runtime_proc.os.killpg"), \
             mock.patch("omnicli.runtime_proc.os.waitid", side_effect=lambda *_a: wait_seq.pop(0), create=True) as wmock, \
             mock.patch("omnicli.runtime_proc.os.P_PID", 1, create=True), \
             mock.patch("omnicli.runtime_proc.os.WEXITED", 4, create=True), \
             mock.patch("omnicli.runtime_proc.os.WNOWAIT", 16777216, create=True):
            runtime_proc.terminate_process_group(linux_proc, grace=0.5, force_kill=False)
        self.assertEqual(wmock.call_count, 2)

        # Waitid path (or force_kill path) cleans up cleanly as well
        if hasattr(os, "waitid") and hasattr(os, "WNOWAIT"):
            proc2 = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(10)"],
                cwd=str(self.tmp),
                start_new_session=True,
            )
            with mock.patch("omnicli.runtime_proc._HAS_WAITID", True):
                runtime_proc.terminate_process_group(proc2, grace=1.0, force_kill=False)
            self.assertIsNotNone(proc2.returncode)


class TestStreamsAndPostEOF(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="omnicli-m6-stream-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_utf8_incremental_truncation_long_line_and_callback_isolation(self):
        # 1. Split multi-byte UTF-8 sequence across chunks + invalid byte -> clean flush
        lines = []

        def noisy_cb(line: str):
            lines.append(line)
            raise RuntimeError("listener bug")

        cmd = (
            "import sys, time; "
            "sys.stdout.buffer.write(b'\\xf0\\x9f'); sys.stdout.buffer.flush(); "
            "time.sleep(0.05); "
            "sys.stdout.buffer.write(b'\\x9a\\x80\\n\\xff'); sys.stdout.buffer.flush()"
        )
        res = runtime_proc.run_monitored(
            [sys.executable, "-c", cmd],
            cwd=self.tmp,
            env=dict(os.environ),
            on_stdout_line=noisy_cb,
            capture_stderr=False,
        )
        self.assertEqual(res.exit_code, 0)
        self.assertEqual(res.stderr, "")
        self.assertIn("\U0001f680", res.stdout)
        self.assertIn("\ufffd", res.stdout)
        self.assertGreaterEqual(len(lines), 1)

        # 2. Mid-rune UTF-8 truncation with max_output_bytes=4 on 'a🚀b' (1 + 4 + 1 bytes)
        trunc_res = runtime_proc.run_monitored(
            [sys.executable, "-c", "import sys; sys.stdout.buffer.write('a\\U0001f680b'.encode('utf-8'))"],
            cwd=self.tmp,
            env=dict(os.environ),
            max_output_bytes=4,
        )
        self.assertTrue(trunc_res.truncated)
        self.assertEqual(trunc_res.stdout, "a")
        self.assertLessEqual(len(trunc_res.stdout.encode("utf-8")), 4)

        # 3. Single >max_bytes line without newline flushes bounded chunk to callback and stores safely
        seen_long = []
        long_res = runtime_proc.run_monitored(
            [sys.executable, "-c", "import sys; sys.stdout.write('Z' * 10000)"],
            cwd=self.tmp,
            env=dict(os.environ),
            max_output_bytes=2048,
            on_stdout_line=seen_long.append,
        )
        self.assertTrue(long_res.truncated)
        self.assertEqual(len(long_res.stdout), 2048)
        self.assertTrue(seen_long)
        self.assertLessEqual(len(seen_long[0]), 2048)

    def test_post_eof_timeout_and_cancel_after_fd_close(self):
        # Child closes fds 1 and 2 immediately then sleeps past timeout -> must still reap cleanly
        pid_file = self.tmp / "child.pid"
        close_early = (
            "import os, time; "
            f"open({str(pid_file)!r}, 'w').write(str(os.getpid())); "
            "os.close(1); os.close(2); time.sleep(30)"
        )
        res = runtime_proc.run_monitored(
            [sys.executable, "-c", close_early],
            cwd=self.tmp,
            env=dict(os.environ),
            timeout=0.35,
            grace=0.05,
        )
        self.assertTrue(res.timed_out)
        self.assertEqual(res.exit_code, 124)
        child_pid = int(pid_file.read_text(encoding="utf-8"))
        with self.assertRaises(ProcessLookupError):
            os.kill(child_pid, 0)

        # Same post-EOF sleep interrupted by CancelToken (properly closed + joined timer)
        with runtime_proc.CancelToken() as tok:
            timer = threading.Timer(0.15, tok.cancel)
            timer.start()
            try:
                res2 = runtime_proc.run_monitored(
                    [sys.executable, "-c", close_early],
                    cwd=self.tmp,
                    env=dict(os.environ),
                    timeout=5.0,
                    cancel_token=tok,
                    grace=0.05,
                )
            finally:
                timer.cancel()
                timer.join(timeout=2.0)
        self.assertTrue(res2.cancelled)

        # Broken register_proc callback must not crash run_monitored
        res3 = runtime_proc.run_monitored(
            [sys.executable, "-c", "print('ok')"],
            cwd=self.tmp,
            env=dict(os.environ),
            register_proc=lambda _p: (_ for _ in ()).throw(RuntimeError("reg fail")),
            unregister_proc=lambda _p: (_ for _ in ()).throw(AssertionError("should not unregister")),
        )
        self.assertEqual(res3.exit_code, 0)


class TestPipelineMonitored(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="omnicli-m6-pipe-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_pipefail_edge_vectors(self):
        self.assertEqual(runtime_proc._pipefail_exit_code([]), 1)
        self.assertEqual(runtime_proc._pipefail_exit_code([0, 141]), 141)
        self.assertEqual(runtime_proc._pipefail_exit_code([3, 141, 0]), 3)
        self.assertEqual(runtime_proc._pipefail_exit_code([141, 0]), 0)
        self.assertEqual(runtime_proc._pipefail_exit_code([None, 0]), 1)

    def test_empty_missing_segment_kills_prior_and_out_null_timeout(self):
        empty = runtime_proc.run_pipeline_monitored([], cwd=self.tmp, env=dict(os.environ))
        self.assertEqual(empty.exit_code, 1)

        # Segment 1 missing executable must kill already-started Segment 0
        with mock.patch("omnicli.runtime_proc.terminate_process_group", wraps=runtime_proc.terminate_process_group) as killer:
            miss = runtime_proc.run_pipeline_monitored(
                [
                    runtime_proc.PipelineSegmentSpec([sys.executable, "-c", "import time; time.sleep(20)"]),
                    runtime_proc.PipelineSegmentSpec(["definitely_missing_binary_m6_xyz"]),
                ],
                cwd=self.tmp,
                env=dict(os.environ),
            )
        self.assertEqual(miss.exit_code, 127)
        self.assertIn("command not found", miss.stderr)
        self.assertGreaterEqual(killer.call_count, 1)

        # Pipeline with all stdio /dev/null times out cleanly at deadline
        null_timeout = runtime_proc.run_pipeline_monitored(
            [runtime_proc.PipelineSegmentSpec(
                [sys.executable, "-c", "import time; time.sleep(20)"],
                out_null=True,
                err_null=True,
            )],
            cwd=self.tmp,
            env=dict(os.environ),
            timeout=0.3,
        )
        self.assertTrue(null_timeout.timed_out)
        self.assertEqual(null_timeout.exit_code, 124)

        # Pipeline with err_to_out merges stderr into stdout cleanly
        merged = runtime_proc.run_pipeline_monitored(
            [runtime_proc.PipelineSegmentSpec(
                [sys.executable, "-c", "import sys; sys.stdout.write('out\\n'); sys.stderr.write('err\\n')"],
                err_to_out=True,
            )],
            cwd=self.tmp,
            env=dict(os.environ),
        )
        self.assertEqual(merged.exit_code, 0)
        self.assertIn("out", merged.stdout)
        self.assertIn("err", merged.stdout)

        # Cancel pipeline mid-run via CancelToken (properly closed + joined timer)
        with runtime_proc.CancelToken() as tok:
            timer = threading.Timer(0.15, tok.cancel)
            timer.start()
            try:
                cancelled_pipe = runtime_proc.run_pipeline_monitored(
                    [runtime_proc.PipelineSegmentSpec([sys.executable, "-c", "import time; time.sleep(10)"])],
                    cwd=self.tmp,
                    env=dict(os.environ),
                    timeout=5.0,
                    cancel_token=tok,
                )
            finally:
                timer.cancel()
                timer.join(timeout=2.0)
        self.assertTrue(cancelled_pipe.cancelled)
        self.assertEqual(cancelled_pipe.exit_code, 130)

        # os.killpg OSError falls back to proc.terminate()/proc.kill() gracefully
        fake_proc = mock.Mock(pid=999999, returncode=None)
        fake_proc.wait.side_effect = subprocess.TimeoutExpired("x", 0.05)
        with mock.patch("omnicli.runtime_proc.os.killpg", side_effect=OSError("no such pgid")), \
             mock.patch("omnicli.runtime_proc._HAS_WAITID", False):
            runtime_proc.terminate_process_group(fake_proc, grace=0.02, force_kill=False)
        self.assertTrue(fake_proc.terminate.called)
        self.assertTrue(fake_proc.kill.called)


if __name__ == "__main__":
    unittest.main()
