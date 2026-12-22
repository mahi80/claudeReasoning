from __future__ import annotations

import importlib
import json
import os
import select
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from openai import APITimeoutError, OpenAI

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "harness"))


class StallingModel(BaseHTTPRequestHandler):
    """A model server that sends its headers and one chunk, then nothing until released."""
    release = threading.Event()

    def log_message(self, *args):
        pass

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        chunk = {"id": "c", "object": "chat.completion.chunk", "created": 0, "model": "m",
                 "choices": [{"index": 0, "delta": {"content": "thinking"}, "finish_reason": None}]}
        self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
        self.wfile.flush()
        self.release.wait(10)


class TricklingModel(BaseHTTPRequestHandler):
    """A model server that keeps sending a chunk every 0.2 s, so only the call timer ends it."""
    release = threading.Event()

    def log_message(self, *args):
        pass

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        chunk = {"id": "c", "object": "chat.completion.chunk", "created": 0, "model": "m",
                 "choices": [{"index": 0, "delta": {"content": "."}, "finish_reason": None}]}
        try:
            while not self.release.wait(0.2):
                self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
                self.wfile.flush()
        except OSError:
            pass


class StallsLate(BaseHTTPRequestHandler):
    """A model server that streams a chunk every 0.1 s for 1.8 s and then nothing, as a pod that
    stops part-way through a reply does. It notes when it began the reply and when it sees the
    client hang up."""
    protocol_version = "HTTP/1.1"        # chunked, as vLLM streams
    release = threading.Event()
    answered: list[float] = []
    hung_up: list[float] = []

    def log_message(self, *args):
        pass

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        chunk = {"id": "c", "object": "chat.completion.chunk", "created": 0, "model": "m",
                 "choices": [{"index": 0, "delta": {"content": "."}, "finish_reason": None}]}
        line = ("data: " + json.dumps(chunk) + "\n\n").encode()
        start = time.monotonic()
        self.answered.append(start)
        try:
            while time.monotonic() - start < 1.8:
                self.wfile.write(b"%x\r\n%s\r\n" % (len(line), line))
                self.wfile.flush()
                time.sleep(0.1)
            while not self.release.is_set():
                if select.select([self.connection], [], [], 0.05)[0] and not self.connection.recv(1):
                    break
        except OSError:
            pass
        self.hung_up.append(time.monotonic())


class EndsWhenClosed:
    """A model stream that yields its chunks, then ends without an error once closed, the
    way a body that runs to the end of the connection ends when the call timer shuts it down."""

    def __init__(self, *chunks):
        self.chunks, self.closed = chunks, threading.Event()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def close(self):
        self.closed.set()

    def __iter__(self):
        yield from self.chunks
        self.closed.wait(10)


class FailsWhenClosed(EndsWhenClosed):
    """A model stream that yields its chunks, then fails once closed, the way a socket
    closed from another thread behaves on Windows."""

    def __iter__(self):
        yield from self.chunks
        self.closed.wait(10)
        raise ConnectionResetError("stream closed")


class RaisesOnRead(EndsWhenClosed):
    """A model stream whose first read fails, as the SDK's own timeout does."""

    def __init__(self, error):
        super().__init__()
        self.error = error

    def __iter__(self):
        raise self.error
        yield


class TimesOutAfter(EndsWhenClosed):
    """A model stream that yields its chunks, waits, then fails with the given error, the
    way the SDK's read timeout ends a stream. Given a Clock, it moves that clock on instead
    of waiting, so the call timer has no time to fire first."""

    def __init__(self, error, after, *chunks, clock=None):
        super().__init__(*chunks)
        self.error, self.after, self.clock = error, after, clock

    def __iter__(self):
        yield from self.chunks
        if self.clock:
            self.clock.skipped += self.after
        else:
            time.sleep(self.after)
        raise self.error


class ReadsSocket(EndsWhenClosed):
    """A model stream that yields its chunks, then blocks reading a real socket, as httpx2 does,
    until data, its end or an error. It has the response attributes the call timer looks at, and
    notes whether the socket was still open when the read ended."""

    def __init__(self, *chunks, closed=False):
        super().__init__(*chunks)
        self.sock, self.peer = socket.socketpair()
        network = SimpleNamespace(get_extra_info=lambda name: self.sock if name == "socket" else None)
        self.response = SimpleNamespace(extensions={"network_stream": network}, http_version="HTTP/1.1",
                                        is_closed=closed)
        self.ended = None                     # (seconds into the read, socket still open)
        self.closer = None

    def __exit__(self, *exc):                # the SDK's stream closes itself on leaving `with`
        self.close()
        return False

    def close(self):
        self.closer = self.closer or threading.current_thread()
        self.closed.set()
        self.sock.close()

    def __iter__(self):
        yield from self.chunks
        self.sock.settimeout(5.0)
        start = time.monotonic()
        try:
            data = self.sock.recv(1)
        except OSError:
            data = b""
        self.ended = (time.monotonic() - start, self.sock.fileno() != -1)
        if not data:
            raise ConnectionResetError("stream ended")


class Clock:
    """mini_harness's time module for one test: the real one, except that monotonic() runs
    ahead by the seconds a stream skipped instead of waiting for them."""

    def __init__(self):
        self.skipped = 0.0

    def __getattr__(self, name):
        return getattr(time, name)

    def monotonic(self):
        return time.monotonic() + self.skipped


class StoppedClock(Clock):
    """A Clock that stands still but for the seconds a stream skipped, for a test that puts a
    deadline a moment away: however slow the machine, that moment does not pass."""

    def __init__(self):
        super().__init__()
        self.start = time.monotonic()

    def monotonic(self):
        return self.start + self.skipped


def sdk_timeout():
    return APITimeoutError(httpx.Request("POST", "http://127.0.0.1:9/v1"))


def httpx_timeout():
    """The read timeout openai 2.x lets out of a stream that has started, unwrapped."""
    return httpx.ReadTimeout("timed out", request=httpx.Request("POST", "http://127.0.0.1:9/v1"))


def dropped_connection():
    """What httpx raises when the server resets the connection mid-stream: no timeout."""
    return httpx.ReadError("connection reset", request=httpx.Request("POST", "http://127.0.0.1:9/v1"))


def chunk(content, finish=None):
    return SimpleNamespace(usage=None, choices=[SimpleNamespace(
        finish_reason=finish, delta=SimpleNamespace(content=content, tool_calls=None))])


class EvalOutcomeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with patch.dict(os.environ, {"LLM_API_KEY": "EMPTY", "LLM_BASE_URL": "http://127.0.0.1:9/v1"}):
            cls.e = importlib.import_module("run_evals")
        cls.addClassCleanup(cls.e.h.client.close)
        cls.real_run_agent = staticmethod(cls.e.h.run_agent)    # not bound to the test case

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="eval-outcomes-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()   # Windows runners give 8.3 short temp paths
        self.enterContext(patch.object(self.e.h, "WORKSPACE", self.root / "eval-workspace"))
        self.enterContext(patch.object(self.e.h, "TRACE_FILE", self.root / "trace.jsonl"))
        self.agent = self.enterContext(patch.object(self.e.h, "run_agent", return_value="completed"))
        self.real_run = subprocess.run
        self.checker = self.enterContext(patch.object(
            self.e.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")))
        self.case = {"id": "fixture", "task": "Complete a safe fixture", "check_py": "pass"}

    def run_case(self, **kwargs):
        return self.e.run_case(self.case, **kwargs)

    def test_unassisted_success_is_pass(self):
        row = self.run_case()
        self.assertEqual(row["outcome"], "pass")
        self.assertTrue(row["passed"])
        self.assertFalse(row["assisted"])
        self.assertEqual(row["why"], "")
        self.assertIn("-I", self.checker.call_args.args[0])

    def test_nonzero_grader_exit_is_fail_with_its_reason(self):
        self.checker.return_value = subprocess.CompletedProcess([], 1, "", "wrong result")
        row = self.run_case()
        self.assertEqual(row["outcome"], "fail")
        self.assertFalse(row["passed"])
        self.assertEqual(row["why"], "wrong result")

    def test_model_failure_is_invalid_and_does_not_run_grader(self):
        self.agent.side_effect = RuntimeError("sensitive provider response")
        row = self.run_case()
        self.assertEqual(row["outcome"], "invalid")
        self.assertFalse(row["passed"])
        self.assertEqual(row["why"], "RUN FAILED: RuntimeError")
        self.checker.assert_not_called()

    def test_python_execution_timeout_is_timeout(self):
        self.agent.side_effect = TimeoutError("sensitive timeout details")
        row = self.run_case()
        self.assertEqual(row["outcome"], "timeout")
        self.assertFalse(row["passed"])
        self.checker.assert_not_called()

    def test_model_sdk_timeout_is_timeout(self):
        self.agent.side_effect = APITimeoutError(httpx.Request("POST", "http://127.0.0.1:9/v1"))
        self.assertEqual(self.run_case()["outcome"], "timeout")
        self.checker.assert_not_called()

    def test_stalled_model_stream_is_timeout_not_invalid(self):
        StallingModel.release.clear()
        server = ThreadingHTTPServer(("127.0.0.1", 0), StallingModel)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(StallingModel.release.set)
        stalled = OpenAI(base_url=f"http://127.0.0.1:{server.server_address[1]}/v1", api_key="EMPTY")
        self.addCleanup(stalled.close)
        with patch.object(self.e.h, "client", stalled), patch.object(self.e.h, "CALL_TIMEOUT", 1.0),                 patch.object(self.e.h, "run_agent", self.real_run_agent), redirect_stderr(StringIO()) as err:
            row = self.run_case()
        self.assertEqual(row["outcome"], "timeout")
        self.assertEqual(row["why"], "RUN FAILED: TimeoutError")
        self.assertIn("exceeded its 1-second limit", err.getvalue())
        # Only the grader counts: on Linux the SDK's platform probe runs `uname -p` through the
        # same patched subprocess.run.
        graders = [c for c in self.checker.call_args_list if c.args and c.args[0][:2] == [sys.executable, "-I"]]
        self.assertEqual(graders, [])

    def call_with(self, stream, call_timeout=1.0, run_seconds=None):
        fake = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **kwargs: stream)))
        fake.with_options = lambda **kwargs: fake
        with patch.object(self.e.h, "RUN_MAX_SECONDS", run_seconds or self.e.h.RUN_MAX_SECONDS):
            self.budget = self.e.h.RunBudget(self.e.h.EFFORTS["medium"])
        token = self.e.h.BUDGET.set(self.budget)
        try:
            with patch.object(self.e.h, "client", fake), patch.object(self.e.h, "CALL_TIMEOUT", call_timeout):
                return self.e.h.call_model([{"role": "user", "content": "fixture"}], [])
        finally:
            self.e.h.BUDGET.reset(token)

    def test_reply_cut_off_by_the_call_timer_is_a_timeout_even_without_an_error(self):
        with self.assertRaisesRegex(TimeoutError, "exceeded its 1-second limit"):
            self.call_with(EndsWhenClosed(chunk("partial")))

    def test_complete_reply_survives_a_late_call_timer(self):
        reply = self.call_with(EndsWhenClosed(chunk("done", finish="stop")))
        self.assertEqual(reply.text, "done")

    def test_complete_reply_survives_a_stream_that_fails_once_the_timer_closes_it(self):
        reply = self.call_with(FailsWhenClosed(chunk("done", finish="stop")))
        self.assertEqual(reply.text, "done")

    def test_sdk_timeout_at_the_call_limit_becomes_the_call_timeout(self):
        with self.assertRaisesRegex(TimeoutError, r"exceeded its 1-second limit \(APITimeoutError\)") as caught:
            self.call_with(TimesOutAfter(sdk_timeout(), 0.95))
        self.assertIsInstance(caught.exception.__cause__, APITimeoutError)
        self.assertFalse(self.budget.stopped)

    def test_httpx_read_timeout_at_the_call_limit_becomes_the_call_timeout(self):
        # openai 2.x lets httpx's own read timeout out of a stream that has started. The
        # stream moves the harness's clock to the limit instead of waiting, so that timeout,
        # not the call timer, ends the call every time.
        clock = Clock()
        with patch.object(self.e.h, "time", clock), self.assertRaisesRegex(
                TimeoutError, r"exceeded its 1-second limit \(ReadTimeout\)") as caught:
            self.call_with(TimesOutAfter(httpx_timeout(), 1.0, clock=clock))
        self.assertIsInstance(caught.exception.__cause__, httpx.ReadTimeout)
        self.assertFalse(self.budget.stopped)

    def test_early_sdk_timeout_is_left_as_the_sdk_reported_it_even_late_in_a_run(self):
        # 300 s are left, less than the 600-second call limit: a connection the system gave
        # up on early is neither the run's deadline nor the call's limit.
        with self.assertRaises(APITimeoutError):
            self.call_with(RaisesOnRead(sdk_timeout()), call_timeout=600.0, run_seconds=300.0)
        self.assertFalse(self.budget.stopped)

    def test_early_httpx_read_timeout_is_left_as_httpx_reported_it(self):
        with self.assertRaises(httpx.ReadTimeout):
            self.call_with(RaisesOnRead(httpx_timeout()), call_timeout=600.0, run_seconds=300.0)
        self.assertFalse(self.budget.stopped)

    def test_timeout_at_the_run_deadline_stops_the_run(self):
        with self.assertRaises(self.e.h.BudgetExceeded):
            self.call_with(TimesOutAfter(sdk_timeout(), 0.7), call_timeout=600.0, run_seconds=1.0)
        self.assertEqual(self.budget.stopped, "time budget")

    def test_httpx_read_timeout_at_the_run_deadline_stops_the_run(self):
        clock = Clock()
        with patch.object(self.e.h, "time", clock), self.assertRaises(self.e.h.BudgetExceeded):
            self.call_with(TimesOutAfter(httpx_timeout(), 0.7, clock=clock), call_timeout=600.0, run_seconds=1.0)
        self.assertEqual(self.budget.stopped, "time budget")

    def test_dropped_connection_at_the_call_limit_is_not_the_call_timeout(self):
        # Only a timeout at the limit, or the call timer firing, is the call's own timeout. A
        # connection reset at that moment stays the ReadError httpx raised, which run_case scores
        # invalid, not timeout. The limit is long and reached on the clock alone, so the call
        # timer cannot fire first.
        def at_the_limit(error):
            clock = Clock()
            with patch.object(self.e.h, "time", clock):
                self.call_with(TimesOutAfter(error, 600.0, clock=clock), call_timeout=600.0, run_seconds=900.0)
        with self.assertRaises(httpx.ReadError):
            at_the_limit(dropped_connection())
        self.assertFalse(self.budget.stopped)
        # A timeout at the same moment is the call's own timeout: call_model measures the call
        # on this test's clock, so the connection above was reset at the call's limit.
        with self.assertRaisesRegex(TimeoutError, r"exceeded its 600-second limit \(ReadTimeout\)"):
            at_the_limit(httpx_timeout())
        self.assertFalse(self.budget.stopped)

    def test_dropped_connection_at_the_run_deadline_does_not_stop_the_run(self):
        # Half a second before the deadline: inside the second in which a timeout is blamed on
        # the deadline. The clock stands still, so a slow machine cannot make the deadline pass,
        # and the run is long, so the call timer cannot fire first. The call's own limit is also
        # 600 s, so this is also the call's last half second: a call-limit check that converted a
        # dropped connection would fail this test too, with the call-limit TimeoutError, as long
        # as call_model measures the call on this clock, which the call-limit test checks.
        def at_the_deadline(error):
            clock = StoppedClock()
            with patch.object(self.e.h, "time", clock):
                self.call_with(TimesOutAfter(error, 599.5, clock=clock), call_timeout=600.0, run_seconds=600.0)
        with self.assertRaises(httpx.ReadError):
            at_the_deadline(dropped_connection())
        self.assertFalse(self.budget.stopped)
        # A timeout at the same moment does stop the run: call_model compares this test's clock
        # with the deadline, so the connection above was reset in the run's last second.
        with self.assertRaises(self.e.h.BudgetExceeded):
            at_the_deadline(httpx_timeout())
        self.assertEqual(self.budget.stopped, "time budget")

    def test_complete_reply_survives_the_sdk_read_timeout(self):
        reply = self.call_with(TimesOutAfter(sdk_timeout(), 0, chunk("done", finish="stop")))
        self.assertEqual(reply.text, "done")

    def test_complete_reply_survives_an_httpx_read_timeout(self):
        reply = self.call_with(TimesOutAfter(httpx_timeout(), 0, chunk("done", finish="stop")))
        self.assertEqual(reply.text, "done")

    def test_stream_that_keeps_sending_past_the_limit_is_ended_by_the_timer(self):
        TricklingModel.release.clear()
        server = ThreadingHTTPServer(("127.0.0.1", 0), TricklingModel)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(TricklingModel.release.set)
        busy = OpenAI(base_url=f"http://127.0.0.1:{server.server_address[1]}/v1", api_key="EMPTY")
        self.addCleanup(busy.close)
        token = self.e.h.BUDGET.set(self.e.h.RunBudget(self.e.h.EFFORTS["medium"]))
        try:
            with patch.object(self.e.h, "client", busy), patch.object(self.e.h, "CALL_TIMEOUT", 1.0):
                with self.assertRaisesRegex(TimeoutError, "exceeded its 1-second limit"):
                    self.e.h.call_model([{"role": "user", "content": "fixture"}], [])
        finally:
            self.e.h.BUDGET.reset(token)

    def serve(self, handler):
        handler.release.clear()
        handler.answered, handler.hung_up = [], []
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(handler.release.set)
        model = OpenAI(base_url=f"http://127.0.0.1:{server.server_address[1]}/v1", api_key="EMPTY")
        self.addCleanup(model.close)
        return model

    def call_stalling_late(self, call_timeout, run_seconds=None):
        """call_model against StallsLate; returns its error and the seconds from the start of the
        reply to the end of the call and to the server's notice of the hang-up."""
        model = self.serve(StallsLate)
        with patch.object(self.e.h, "RUN_MAX_SECONDS", run_seconds or self.e.h.RUN_MAX_SECONDS):
            self.budget = self.e.h.RunBudget(self.e.h.EFFORTS["medium"])
        token = self.e.h.BUDGET.set(self.budget)
        try:
            with patch.object(self.e.h, "client", model), patch.object(self.e.h, "CALL_TIMEOUT", call_timeout):
                self.e.h.call_model([{"role": "user", "content": "fixture"}], [])
        except Exception as err:
            error = err
        else:
            self.fail("call_model returned a reply the server never finished")
        finally:
            self.e.h.BUDGET.reset(token)
        ended = time.monotonic()
        waited = ended + 2
        while not StallsLate.hung_up and time.monotonic() < waited:
            time.sleep(0.02)
        # From the start of the reply, as the call's limit runs from its headers: a process's
        # first request can take half a second to send (the SDK's platform probe on Windows).
        start = StallsLate.answered[0]
        return error, ended - start, (StallsLate.hung_up or [float("inf")])[0] - start

    def test_stream_that_stalls_just_before_the_limit_ends_at_the_limit(self):
        # Chunks for 1.8 s, then nothing. Each read may wait the whole 2-second limit, so only the
        # call timer can end the call at 2 s. On Linux a socket closed under a blocked read does
        # not end the read: the call ran on to about 3.8 s, and the server heard of it only then.
        error, took, hung_up = self.call_stalling_late(2.0)
        self.assertIsInstance(error, TimeoutError)
        self.assertIn("exceeded its 2-second limit", str(error))
        self.assertLess(took, 3.0)
        self.assertLess(hung_up, 3.0)

    def test_stream_that_stalls_just_before_the_run_deadline_stops_the_run_at_it(self):
        error, took, hung_up = self.call_stalling_late(600.0, run_seconds=2.0)
        self.assertIsInstance(error, self.e.h.BudgetExceeded)
        self.assertEqual(self.budget.stopped, "time budget")
        self.assertLess(took, 3.0)
        self.assertLess(hung_up, 3.0)

    @unittest.skipIf(os.name == "nt", "Windows ends a read when another thread closes its socket")
    def test_call_timer_ends_a_blocked_read_without_closing_its_socket(self):
        # Elsewhere a read blocked on a socket that another thread closes waits for its own
        # timeout, and the descriptor number can meanwhile pass to another connection. The timer
        # shuts the socket down instead: the read ends at once with its socket still open, and
        # the calling thread closes the stream as the error unwinds it.
        stream = ReadsSocket(chunk("partial"))
        self.addCleanup(stream.peer.close)
        with self.assertRaisesRegex(TimeoutError, "exceeded its 1-second limit"):
            self.call_with(stream)
        seconds, still_open = stream.ended
        self.assertLess(seconds, 2.5)        # the read's own timeout is 5 s
        self.assertTrue(still_open)
        self.assertIs(stream.closer, threading.current_thread())

    def test_call_timer_shuts_down_only_a_reply_still_streaming_over_http1(self):
        with patch.object(self.e.h, "CLOSE_ENDS_READS", False):
            streaming = ReadsSocket()
            self.addCleanup(streaming.close)
            self.addCleanup(streaming.peer.close)
            self.e.h.stream_breaker(streaming)()
            streaming.peer.settimeout(2.0)
            self.assertEqual(streaming.peer.recv(1), b"")        # the server sees the hang-up
            self.assertNotEqual(streaming.sock.fileno(), -1)     # left for the reader to close
            # A reply that has ended may have handed its connection to another call.
            ended = ReadsSocket(closed=True)
            self.addCleanup(ended.close)
            self.addCleanup(ended.peer.close)
            self.e.h.stream_breaker(ended)()
            ended.peer.settimeout(0.3)
            with self.assertRaises(TimeoutError):
                ended.peer.recv(1)
            # An HTTP/2 connection carries other calls' streams; a stream without a socket can
            # only be closed.
            shared = ReadsSocket()
            shared.response.http_version = "HTTP/2"
            self.addCleanup(shared.close)
            self.addCleanup(shared.peer.close)
            self.assertEqual(self.e.h.stream_breaker(shared), shared.close)
            plain = EndsWhenClosed()
            self.assertEqual(self.e.h.stream_breaker(plain), plain.close)

    def test_call_timeout_must_be_a_positive_number(self):
        for value in (0.0, -1.0, float("nan"), float("inf"), 1e300):
            with self.subTest(value=value), patch.object(self.e.h, "CALL_TIMEOUT", value):
                with self.assertRaisesRegex(ValueError, "LLM_CALL_TIMEOUT must be a positive number"):
                    self.e.h.RunBudget(self.e.h.EFFORTS["medium"])

    def test_an_invalid_call_timeout_fails_the_run_not_the_import(self):
        # Importing must work, so that each command-line tool reports the error its own way.
        done = self.real_run([sys.executable, "-c", "import mini_harness"], cwd=ROOT / "harness",
                             env={**os.environ, "LLM_CALL_TIMEOUT": "0"},
                             capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_another_runs_records_cannot_change_the_outcome(self):
        def busy(*args, **kwargs):
            token = self.e.h.RUN_ID.set("chat-ui-run")         # another run writing the same trace
            try:
                self.e.h.trace("budget_limit", reason="time budget", agent="main")
            finally:
                self.e.h.RUN_ID.reset(token)
            self.e.h.trace("model", agent="main", step=1, output_tokens=3, reasoning_chars=0)
            return "completed"
        self.agent.side_effect = busy
        row = self.run_case()
        self.assertEqual(row["outcome"], "pass")
        self.assertEqual((row["steps"], row["output_tokens"]), (1, 3))

    def test_failure_details_go_to_stderr_and_not_into_the_report(self):
        self.agent.side_effect = RuntimeError("context window exceeded by 512 tokens")
        with redirect_stderr(StringIO()) as err:
            row = self.run_case()
        self.assertEqual(row["why"], "RUN FAILED: RuntimeError")
        self.assertIn("fixture: run failed: RuntimeError: context window exceeded by 512 tokens", err.getvalue())

    def test_shared_deadline_timeout_comes_from_runtime_trace(self):
        def stop(*args, **kwargs):
            self.e.h.trace("budget_limit", reason="time budget", agent="main")
            return "Stopped at the time budget before finishing."
        self.agent.side_effect = stop
        row = self.run_case()
        self.assertEqual(row["outcome"], "timeout")
        self.assertFalse(row["passed"])
        self.checker.assert_not_called()

    def test_non_time_limits_remain_failures(self):
        for reason in ("1-step limit", "token budget", "model cost budget", "independent-review limit"):
            with self.subTest(reason=reason):
                def stop(*args, reason=reason, **kwargs):
                    if reason.endswith("budget"):          # the runtime records budget stops in the trace
                        self.e.h.trace("budget_limit", reason=reason, agent="main")
                    return f"Stopped at the {reason} before finishing."
                self.agent.side_effect = stop
                self.assertEqual(self.run_case()["outcome"], "fail")
        self.checker.assert_not_called()

    def test_review_limit_reached_on_a_review_that_cannot_fit_is_invalid(self):
        def stop(*args, **kwargs):          # what the loop records when its last review cannot start
            self.e.h.trace("context_limit", agent="reviewer")
            self.e.h.trace("review", passed=False, verdict="FAIL\nThe task, the answer and the evidence summary do not fit")
            self.e.h.trace("review_limit", agent="main")
            return "Stopped at the independent-review limit without a PASS verdict. FAIL"
        self.agent.side_effect = stop
        row = self.run_case()
        self.assertEqual(row["outcome"], "invalid")
        self.assertEqual(row["why"], "RUN FAILED: the review did not fit the reviewer's context window")
        self.checker.assert_not_called()

    def test_a_review_that_starts_supersedes_one_that_could_not_fit(self):
        for passed, outcome in ((True, "pass"), (False, "fail")):
            with self.subTest(passed=passed):
                def recover(*args, passed=passed, **kwargs):     # a shorter answer, reviewed for real
                    self.e.h.trace("context_limit", agent="reviewer")
                    self.e.h.trace("review", passed=False, verdict="FAIL")
                    self.e.h.trace("model", agent="reviewer", step=1, output_tokens=1, reasoning_chars=0)
                    self.e.h.trace("review", passed=passed, verdict="PASS" if passed else "FAIL\nMissing requirement")
                    if passed:
                        return "completed"
                    self.e.h.trace("review_limit", agent="main")
                    return "Stopped at the independent-review limit without a PASS verdict. FAIL\nMissing requirement"
                self.agent.side_effect = recover
                self.assertEqual(self.run_case()["outcome"], outcome)

    def stop_after_a_review_that_could_not_fit(self, reason: str, *working: str) -> dict:
        """Score a run whose review could not start, in which the `working` agents then made model
        calls until the run stopped at `reason`, with the records the runtime writes."""
        def stop(*args, **kwargs):
            self.e.h.trace("context_limit", agent="reviewer")
            self.e.h.trace("review", passed=False, verdict="FAIL\nThe task, the answer and the evidence summary do not fit")
            for agent in working:
                self.e.h.trace("model", agent=agent, step=1, output_tokens=1, reasoning_chars=0)
            if reason.endswith("budget"):          # the runtime records budget stops in the trace
                self.e.h.trace("budget_limit", reason=reason, agent="main")
            else:
                self.e.h.trace("step_limit", agent="main")
            return f"Stopped at the {reason} before finishing."
        self.agent.side_effect = stop
        return self.run_case(effort="xhigh")

    def test_time_budget_stop_after_a_review_that_cannot_fit_is_still_a_timeout(self):
        # The time budget is checked first: a run that ran out of time is a timeout, whatever its review.
        self.assertEqual(self.stop_after_a_review_that_could_not_fit("time budget")["outcome"], "timeout")
        self.checker.assert_not_called()

    def test_step_or_token_stop_after_a_review_that_cannot_fit_is_invalid(self):
        # Not only at the review limit: the last review never started, whichever of these ended the run.
        for reason in ("80-step limit", "token budget"):
            with self.subTest(reason=reason):
                row = self.stop_after_a_review_that_could_not_fit(reason)
                self.assertEqual(row["outcome"], "invalid")
                self.assertEqual(row["why"], "RUN FAILED: the review did not fit the reviewer's context window")
        self.checker.assert_not_called()

    def test_only_a_reviewer_model_call_supersedes_a_review_that_could_not_fit(self):
        # The main agent and a worker take up the rejection until a limit stops the run: their
        # model calls do not show that a review started.
        for reason in ("80-step limit", "token budget"):
            with self.subTest(reason=reason):
                row = self.stop_after_a_review_that_could_not_fit(reason, "main", "worker")
                self.assertEqual(row["outcome"], "invalid")
                self.assertEqual(row["why"], "RUN FAILED: the review did not fit the reviewer's context window")
        self.checker.assert_not_called()

    def run_with_real_review(self, answer: str, verdict: str) -> tuple[dict, list[str]]:
        """Score the case at xhigh through the real loop and the real review(). The main agent
        answers `answer`, confirms it at the self-check and repeats it after each rejection;
        every reviewer that starts replies `verdict`. Returns the row and whom each call served."""
        calls = []

        def model(messages, tools, max_tokens, extras=None):
            if messages[0]["role"] == "user":                   # compacting the main agent's history
                calls.append("compact")
                return self.e.h.Reply("summary of earlier work", [])
            if messages[0]["content"].startswith("You are an independent reviewer"):
                calls.append("reviewer")
                return self.e.h.Reply(verdict, [])
            calls.append("main")
            confirm = messages[-1]["content"] == self.e.h.VERIFY_PROMPT       # the self-check
            return self.e.h.Reply("CONFIRMED" if confirm else answer, [])

        with patch.object(self.e.h, "run_agent", self.real_run_agent), \
                patch.object(self.e.h, "call_model", side_effect=model):
            row = self.run_case(effort="xhigh")
        return row, calls

    def test_orchestrator_review_that_cannot_fit_is_invalid_not_a_failure(self):
        # An answer as long as the whole context window leaves no room for any reviewer to start.
        row, calls = self.run_with_real_review("A" * self.e.h.CONTEXT_WINDOW, "PASS")
        self.assertEqual(row["outcome"], "invalid")
        self.assertEqual(row["why"], "RUN FAILED: the review did not fit the reviewer's context window")
        self.assertNotIn("reviewer", calls)
        self.checker.assert_not_called()

    def test_orchestrator_reviewer_rejection_is_a_failure_even_in_the_words_of_the_limit(self):
        # Orchestrator runs, too, are scored from the event review() records, not from a verdict's text.
        limit = ("FAIL\nThe task, the answer and the evidence summary do not fit the reviewer's "
                 "context window; shorten the task or raise LLM_CONTEXT_WINDOW.")
        for verdict in ("FAIL\nMissing requirement", limit):
            with self.subTest(verdict=verdict):
                row, calls = self.run_with_real_review("short answer", verdict)
                self.assertEqual(row["outcome"], "fail")
                self.assertTrue(row["why"].startswith("Stopped at the independent-review limit"), row["why"])
                self.assertEqual(calls.count("reviewer"), 2)      # both reviews started
        self.checker.assert_not_called()

    def test_grader_timeout_is_timeout(self):
        self.checker.side_effect = subprocess.TimeoutExpired("fixture grader", 120)
        row = self.run_case()
        self.assertEqual(row["outcome"], "timeout")
        self.assertFalse(row["passed"])
        self.assertEqual(row["why"], "the check timed out")

    def test_grader_launch_failure_is_invalid_without_sensitive_details(self):
        self.checker.side_effect = FileNotFoundError("sensitive command configuration")
        row = self.run_case()
        self.assertEqual(row["outcome"], "invalid")
        self.assertFalse(row["passed"])
        self.assertEqual(row["why"], "CHECK FAILED: FileNotFoundError")

    def test_invalid_grader_source_is_invalid_before_launch(self):
        self.case["check_py"] = "if"
        row = self.run_case()
        self.assertEqual(row["outcome"], "invalid")
        self.assertFalse(row["passed"])
        self.checker.assert_not_called()

    def test_signalled_grader_is_invalid_not_a_wrong_answer(self):
        self.checker.return_value = subprocess.CompletedProcess([], -9, "", "")
        row = self.run_case()
        self.assertEqual(row["outcome"], "invalid")
        self.assertFalse(row["passed"])

    def test_a_python_grader_reads_an_answer_outside_the_platform_encoding_as_sent(self):
        self.agent.return_value = "DONE: ok ✓"
        self.case["check_py"] = ("import sys\nsys.exit(0 if sys.stdin.read() == 'DONE: ok \\u2713' "
                                 "else 'the answer changed')")
        # the real grader; an answer that cannot be sent leaves it waiting for stdin, here 30 s, not 120
        self.checker.side_effect = lambda *args, **kwargs: self.real_run(*args, **{**kwargs, "timeout": 30})
        row = self.run_case()
        self.assertEqual(row["outcome"], "pass", row["why"])

    def test_a_python_grader_reads_the_agents_files_as_utf8(self):
        self.case["files"] = {"menu.txt": "café ✓\n"}
        self.case["check_py"] = ("import pathlib, sys\nsys.exit(0 if pathlib.Path('menu.txt').read_text() "
                                 "== 'caf\\u00e9 \\u2713\\n' else 'the file changed')")
        self.checker.side_effect = self.real_run
        row = self.run_case()
        self.assertEqual(row["outcome"], "pass", row["why"])

    def test_a_python_graders_own_python_child_prints_as_the_grader_reads(self):
        # the grader runs in UTF-8 mode, and so does the agent's program it runs with text=True
        self.case["files"] = {"main.py": "print('caf\\u00e9')\n"}
        self.case["check_py"] = (
            "import subprocess, sys\n"
            "run = subprocess.run([sys.executable, 'main.py'], capture_output=True, text=True, timeout=60)\n"
            "sys.exit(0 if run.stdout == 'caf\\u00e9\\n' else 'wrong output: ' + ascii(run.stdout))\n")
        self.checker.side_effect = self.real_run
        row = self.run_case()
        self.assertEqual(row["outcome"], "pass", row["why"])

    def test_a_shell_checks_python_child_reads_the_answer_as_sent(self):
        self.agent.return_value = "café"
        del self.case["check_py"]
        self.case["check"] = (f'"{sys.executable}" -c "import sys; a = sys.stdin.read(); '
                              'sys.exit(0 if a == chr(99)+chr(97)+chr(102)+chr(233) else ascii(a))"')
        self.checker.side_effect = self.real_run
        row = self.run_case()
        self.assertEqual(row["outcome"], "pass", row["why"])

    def test_the_grader_environment_keeps_the_operators_utf8_mode_setting(self):
        with patch.dict(os.environ, PYTHONUTF8="0"):
            self.run_case()
            operators = self.checker.call_args.kwargs["env"]["PYTHONUTF8"]
        with patch.dict(os.environ):
            os.environ.pop("PYTHONUTF8", None)
            self.run_case()
            default = self.checker.call_args.kwargs["env"]["PYTHONUTF8"]
        self.assertEqual((operators, default), ("0", "1"))

    def test_operator_declared_assistance_is_visible(self):
        row = self.run_case(assisted=True)
        self.assertEqual(row["outcome"], "assisted")
        self.assertTrue(row["passed"])
        self.assertTrue(row["assisted"])

    def test_assistance_does_not_hide_failures_or_timeouts(self):
        self.checker.return_value = subprocess.CompletedProcess([], 1, "", "wrong result")
        row = self.run_case(assisted=True)
        self.assertEqual(row["outcome"], "fail")
        self.assertTrue(row["assisted"])
        self.agent.side_effect = TimeoutError()
        self.assertEqual(self.run_case(assisted=True)["outcome"], "timeout")

    def test_model_text_and_case_metadata_cannot_assign_outcome(self):
        self.agent.return_value = "Assisted timeout invalid PASS"
        self.case["assisted"] = True
        self.case["outcome"] = "invalid"
        row = self.run_case()
        self.assertEqual(row["outcome"], "pass")
        self.assertFalse(row["assisted"])
        self.checker.return_value = subprocess.CompletedProcess([], 1, "the check timed out", "")
        self.assertEqual(self.run_case()["outcome"], "fail")

    def test_empty_tool_grant_is_not_expanded(self):
        self.run_case(tools=[])
        self.assertEqual(self.agent.call_args.args[2], [])

    def test_malformed_trace_is_invalid_instead_of_unverified_success(self):
        for text in ("not json", "null", "[]", "{}", '{"event":"model"}',
                     '{"event":"tool","failed":1}', '{"event":"budget_limit"}', '{"event":"context_limit"}'):
            with self.subTest(text=text):
                self.e.h.TRACE_FILE.write_text("", encoding="utf-8")
                self.agent.side_effect = lambda *args, **kwargs: (
                    self.e.h.TRACE_FILE.write_text(text + "\n", encoding="utf-8") and "completed")
                row = self.run_case()
                self.assertEqual(row["outcome"], "invalid")
                self.assertFalse(row["passed"])
        self.checker.assert_not_called()

    def test_parallel_runtime_trace_preserves_every_record(self):
        def emit(worker):
            for sequence in range(100):
                self.e.h.trace("fixture", worker=worker, sequence=sequence)
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(emit, range(8)))
        rows = [json.loads(line) for line in self.e.h.TRACE_FILE.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(rows), 800)
        self.assertEqual({(row["worker"], row["sequence"]) for row in rows},
                         {(worker, sequence) for worker in range(8) for sequence in range(100)})

    def test_processes_sharing_one_trace_file_keep_every_record_whole(self):
        # The chat server, the CLIs and deliver.py all default to ./trace.jsonl. On Windows an
        # append is a seek to the end and then a write, and two processes appending at once
        # overwrote and tore each other's records; on Linux an append is one step.
        code = ("import sys, mini_harness as h\n"
                "print('ready', flush=True)\n"
                "sys.stdin.readline()\n"
                "for n in range(3000):\n"
                "    h.trace('fixture', writer=sys.argv[1], sequence=n, padding='x' * (n % 200))\n"
                "h.client.close()\n")
        env = dict(os.environ, PYTHONPATH=str(ROOT / "harness"), LLM_API_KEY="EMPTY",
                   LLM_BASE_URL="http://127.0.0.1:9/v1", AGENT_TRACE=str(self.e.h.TRACE_FILE))
        writers = [subprocess.Popen([sys.executable, "-c", code, name], cwd=self.root, env=env,
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                   for name in ("a", "b")]
        for writer in writers:
            self.addCleanup(writer.kill)
            self.assertEqual(writer.stdout.readline().strip(), b"ready")
        for writer in writers:                              # both start appending at once
            writer.stdin.write(b"go\n")
            writer.stdin.flush()
        for writer in writers:
            _, err = writer.communicate(timeout=120)
            self.assertEqual(writer.returncode, 0, err.decode(errors="replace"))
        lines = self.e.h.TRACE_FILE.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 6000)
        self.assertEqual(sorted((row["writer"], row["sequence"]) for row in map(json.loads, lines)),
                         [(name, n) for name in ("a", "b") for n in range(3000)])

    def test_a_trace_file_that_cannot_be_locked_is_still_appended_to(self):
        # A file system without locks, or another process that keeps the lock, must not end a
        # run: the record goes in as before, at once or after a wait.
        for error in (OSError("no locks on this file system"), BlockingIOError("held"), PermissionError("held")):
            with self.subTest(error=type(error).__name__), patch.object(self.e.h, "TRACE_WAIT", 0.05), \
                    patch.object(self.e.h, "lock_trace", side_effect=error) as lock:
                self.e.h.trace("fixture", error=type(error).__name__)
                if isinstance(error, (BlockingIOError, PermissionError)):
                    self.assertGreater(lock.call_count, 1)          # it waited for the other process
                else:
                    self.assertEqual(lock.call_count, 1)
        rows = [json.loads(line) for line in self.e.h.TRACE_FILE.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([row["error"] for row in rows], ["OSError", "BlockingIOError", "PermissionError"])

    def test_the_trace_can_be_read_while_an_append_holds_its_lock(self):
        # Windows refuses reads of a locked byte, so a lock on one that a reader reads would fail
        # run_evals, which reads the trace while another process may be appending to it.
        self.e.h.trace("fixture", sequence=0)
        with self.e.h.TRACE_FILE.open("ab", buffering=0) as f:
            self.e.h.lock_trace(f, True)
            try:
                self.assertEqual(json.loads(self.e.h.TRACE_FILE.read_text(encoding="utf-8"))["sequence"], 0)
            finally:
                self.e.h.lock_trace(f, False)

    def test_invalid_fixture_path_is_invalid_before_execution(self):
        self.case["files"] = {"../outside.txt": "not permitted"}
        row = self.run_case()
        self.assertEqual(row["outcome"], "invalid")
        self.agent.assert_not_called()
        self.checker.assert_not_called()
        self.assertFalse((self.root / "outside.txt").exists())

    def test_report_keeps_all_outcomes_in_denominator_and_excludes_assisted_passes(self):
        path = self.root / "cases.jsonl"
        path.write_text("\n".join(json.dumps(self.case | {"id": str(n)}) for n in range(5)))
        rows = [{"id": str(n), "outcome": outcome, "passed": outcome in {"pass", "assisted"},
                 "assisted": outcome == "assisted", "steps": 1, "output_tokens": 1,
                 "reasoning_chars": 0, "seconds": 0.0, "tool_calls": 0,
                 "tool_failures": 0, "hit_step_limit": False, "why": ""}
                for n, outcome in enumerate(("pass", "fail", "invalid", "timeout", "assisted"))]
        with patch.object(self.e, "run_case", side_effect=rows), redirect_stdout(StringIO()):
            report = self.e.main(str(path))
        self.assertEqual(report["runs"], 5)
        self.assertEqual(report["pass_rate"], 0.2)
        self.assertEqual(report["outcomes"], dict.fromkeys(("pass", "fail", "invalid", "timeout", "assisted"), 1))
        self.assertEqual(report["assisted_runs"], 1)

    def test_empty_shard_has_no_pass_rate_instead_of_dividing_by_zero(self):
        path = self.root / "cases.jsonl"
        path.write_text(json.dumps(self.case))
        with redirect_stdout(StringIO()):
            report = self.e.main(str(path), shard="1/2")
        self.assertEqual(report["runs"], 0)
        self.assertIsNone(report["pass_rate"])
        self.assertEqual(sum(report["outcomes"].values()), 0)
        self.agent.assert_not_called()

    def test_invalid_repeats_and_shards_fail_before_running_cases(self):
        path = self.root / "cases.jsonl"
        path.write_text(json.dumps(self.case))
        for kwargs in ({"repeats": 0}, {"repeats": -1}, {"shard": "0/0"},
                       {"shard": "-1/2"}, {"shard": "2/2"}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.e.main(str(path), **kwargs)
        self.agent.assert_not_called()

    def test_cli_assisted_flag_and_empty_multilevel_report_need_no_model(self):
        path = self.root / "empty.jsonl"
        path.write_text("")
        env = dict(os.environ, LLM_API_KEY="EMPTY", LLM_BASE_URL="http://127.0.0.1:9/v1",
                   AGENT_WORKSPACE=str(self.root / "cli-eval"), AGENT_MAX_COST_USD="0",
                   NO_PROXY="localhost,.localhost,127.0.0.1,::1",
                   no_proxy="localhost,.localhost,127.0.0.1,::1")
        result = self.real_run([sys.executable, str(ROOT / "harness" / "run_evals.py"), str(path),
                                "--assisted", "--effort", "low", "medium"], env=env,
                               capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("n/a", result.stdout)
        self.assertIn('"pass_rate": null', result.stdout)


class CodingEvalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with patch.dict(os.environ, {"LLM_API_KEY": "EMPTY", "LLM_BASE_URL": "http://127.0.0.1:9/v1"}):
            cls.e = importlib.import_module("run_evals")
            cls.coding = importlib.import_module("coding")
            cls.dt = importlib.import_module("delivery_tools")
        sys.path.insert(0, str(ROOT / "evals"))
        cls.cc = importlib.import_module("coding_cases")
        cls.addClassCleanup(cls.e.h.client.close)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="coding-eval-outcomes-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.enterContext(patch.object(self.dt, "WORKSPACE", self.root / "eval-workspace"))
        self.enterContext(patch.object(self.e.h, "WORKSPACE", self.root / "eval-workspace"))
        self.enterContext(patch.object(self.e.h, "TRACE_FILE", self.root / "trace.jsonl"))
        self.enterContext(patch.object(self.e.h, "CHECKPOINT_DIR", self.root / "checkpoints"))
        self.enterContext(patch.object(self.e.h, "SKILLS_DIR", self.root / "skills"))
        self.enterContext(patch.object(self.e.h, "call_model", side_effect=AssertionError("no external inference")))
        self.config = self.root / "delivery.json"
        self.config.write_text(json.dumps({"home": str(self.root / "home"), "checks": {"tests": {
            "argv": [sys.executable, "-I", "-B", "_check.py"], "timeout": 10}}, "gate": ["tests"]}),
            encoding="utf-8")
        self.coding.configure(str(self.config))
        self.e.prepare_checks(self.dt.required())
        self.addCleanup(self.dt.close)
        self.case = {"id": "fixture", "task": "Implement the requested artifact",
                     "files": {"artifact.txt": "ready", "_check.py": "pass\n"},
                     "check_py": "from pathlib import Path\nassert Path('artifact.txt').read_text() == 'ready'"}

    def test_ten_cases_use_real_tool_loop_gates_and_read_only_review(self):
        exported = [json.loads(line) for line in (ROOT / "evals" / "tasks.coding.jsonl").read_text().splitlines()]
        for case, reference in zip(exported, self.cc.CASES):
            with self.subTest(case=case["id"]):
                budgets = []
                steps = [("read_file", {"path": "missing-file.txt"}),
                         ("run_checks", {"name": "tests", "reason": "reproduce starter failure"})]
                steps += [("write_file", {"path": path, "content": text})
                          for path, text in reference["solution"].items()]
                steps += [("run_checks", {"name": "tests", "reason": "verify repair"})]
                def model(messages, tools, max_tokens, extras=None):
                    budgets.append(self.e.h.BUDGET.get())
                    names = {tool.name for tool in tools}
                    results = [message["content"] for message in messages if message["role"] == "tool"]
                    if messages[0]["content"].startswith("You are an independent reviewer"):
                        self.assertLessEqual(names, {"read_file", "list_dir", "think", "list_evidence", "read_evidence"})
                        self.assertIn('"agent": "gate"', messages[1]["content"])
                        if results:
                            return self.e.h.Reply("PASS", [])
                        name, arguments = "read_file", {"path": next(iter(reference["solution"]))}
                    else:
                        self.assertFalse(names & {"run_shell", "git_commit", "git_push_pr"})
                        if len(results) >= len(steps):
                            self.assertTrue(any(result.startswith("exit=1") for result in results))
                            self.assertTrue(results[-1].startswith("exit=0"))
                            return self.e.h.Reply("Implemented and checked the requested repair.", [])
                        name, arguments = steps[len(results)]
                    return self.e.h.Reply("", [{"id": str(len(budgets)), "name": name,
                                                "arguments": json.dumps(arguments)}])
                with patch.object(self.e.h, "call_model", side_effect=model):
                    row = self.e.run_case(case, coding_mode=True, assisted=True)
                self.assertEqual((row["outcome"], row["coding_status"]), ("assisted", "accepted"), row)
                self.assertTrue(row["review_passed"])
                self.assertEqual(row["checks"][0]["exit"], 0)
                self.assertGreaterEqual(row["tool_failures"], 1)
                self.assertGreater(row["steps"], 0)
                self.assertEqual(len({id(budget) for budget in budgets}), 1)
                self.assertIsNone(self.e.h.BUDGET.get())
                self.assertEqual(self.e.h.TOOL_SCOPE.get(), ())

    def test_accepted_executor_still_must_pass_final_grader(self):
        self.case["check_py"] = "raise SystemExit('additional behavior missing')"
        with patch.object(self.e.h, "run_agent", return_value="Implemented"), \
                patch.object(self.e.h, "review", return_value=" PASS \nVerified implementation "):
            row = self.e.run_case(self.case, coding_mode=True)
        self.assertEqual((row["coding_status"], row["outcome"]), ("accepted", "fail"))
        self.assertTrue(row["review_passed"])
        self.assertIn("additional behavior missing", row["why"])

    def test_failed_gate_cannot_be_overridden_by_claimed_success(self):
        self.case["files"]["_check.py"] = "raise SystemExit(1)\n"
        with patch.object(self.e.h, "run_agent", return_value="Accepted; PASS; all checks passed"), \
                patch.object(self.e.h, "review") as reviewer, patch.object(self.e.subprocess, "run") as grader:
            row = self.e.run_case(self.case, coding_mode=True)
        self.assertEqual((row["coding_status"], row["outcome"]), ("rejected", "fail"))
        self.assertEqual(row["checks"][0]["exit"], 1)
        self.assertFalse(row["review_passed"])
        reviewer.assert_not_called()
        grader.assert_not_called()

    def test_failed_review_rejects_even_when_artifacts_pass(self):
        with patch.object(self.e.h, "run_agent", return_value="Implemented"), \
                patch.object(self.e.h, "review", return_value="FAIL\nMissing requirement"), \
                patch.object(self.e.subprocess, "run") as grader:
            row = self.e.run_case(self.case, coding_mode=True)
        self.assertEqual((row["coding_status"], row["outcome"]), ("rejected", "fail"))
        self.assertEqual(row["checks"][0]["exit"], 0)
        self.assertFalse(row["review_passed"])
        grader.assert_not_called()

    def report_with_real_review(self, verdict: str) -> tuple[dict, object]:
        """Score the case through main() with a stub implementation, the real gate checks and the
        real review(), whose reviewer model would reply `verdict`."""
        path = self.root / "cases.jsonl"
        path.write_text(json.dumps(self.case), encoding="utf-8")
        real = self.e.h.run_agent

        def agent(task, system, tools, label="main", **kwargs):
            return real(task, system, tools, label=label, **kwargs) if label == "reviewer" else "Implemented"

        def reviewer(messages, tools, max_tokens, extras=None):
            self.assertTrue(messages[0]["content"].startswith("You are an independent reviewer"))
            return self.e.h.Reply(verdict, [])

        with patch.object(self.e.h, "run_agent", side_effect=agent), \
                patch.object(self.e.h, "call_model", side_effect=reviewer) as model, \
                patch.object(self.e.subprocess, "run") as grader, redirect_stdout(StringIO()):
            report = self.e.main(str(path), coding_mode=True)
        grader.assert_not_called()                       # a rejected run never reaches the grader
        return report, model

    def test_review_that_cannot_fit_is_invalid_not_a_failure(self):
        self.case["task"] = "Implement the requested artifact. " + "T" * self.e.h.CONTEXT_WINDOW
        report, model = self.report_with_real_review("PASS")
        row = report["rows"][0]
        self.assertEqual((row["coding_status"], row["outcome"]), ("rejected", "invalid"))
        self.assertEqual(row["why"], "RUN FAILED: the review did not fit the reviewer's context window")
        self.assertEqual((row["checks"][0]["exit"], row["review_passed"]), (0, False))
        self.assertEqual(report["outcomes"], {"pass": 0, "fail": 0, "invalid": 1, "timeout": 0, "assisted": 0})
        self.assertEqual(report["coding_outcomes"]["rejected"], 1)
        model.assert_not_called()                        # no reviewer started
        events = [json.loads(line) for line in self.e.h.TRACE_FILE.read_text(encoding="utf-8").splitlines()]
        self.assertIn(("context_limit", "reviewer", "eval-fixture-medium"),
                      [(e["event"], e.get("agent"), e["run"]) for e in events])

    def test_reviewer_rejection_is_a_failure_even_in_the_words_of_the_limit(self):
        limit = ("FAIL\nThe task, the answer and the evidence summary do not fit the reviewer's "
                 "context window; shorten the task or raise LLM_CONTEXT_WINDOW.")
        for verdict in ("FAIL\nMissing requirement", limit):
            with self.subTest(verdict=verdict):
                report, model = self.report_with_real_review(verdict)
                row = report["rows"][0]
                self.assertEqual((row["coding_status"], row["outcome"]), ("rejected", "fail"))
                self.assertFalse(row["review_passed"])
                self.assertEqual((report["outcomes"]["fail"], report["outcomes"]["invalid"]), (1, 0))
                model.assert_called_once()

    def test_stopped_implementation_never_runs_gates_or_grader(self):
        with patch.object(self.e.h, "run_agent", return_value="Stopped at the token budget"), \
                patch.object(self.dt, "run_check") as gate, patch.object(self.e.subprocess, "run") as grader:
            row = self.e.run_case(self.case, coding_mode=True, assisted=True)
        self.assertEqual((row["coding_status"], row["outcome"]), ("stopped", "fail"))
        self.assertFalse(row["passed"])
        gate.assert_not_called()
        grader.assert_not_called()

    def test_gate_and_review_deadlines_are_timeouts_not_passes(self):
        for target, attribute in ((self.dt, "run_check"), (self.e.h, "review")):
            with self.subTest(stage=attribute), patch.object(self.e.h, "run_agent", return_value="Implemented"), \
                    patch.object(target, attribute, side_effect=self.e.h.BudgetExceeded("time budget")), \
                    patch.object(self.e.subprocess, "run") as grader:
                row = self.e.run_case(self.case, coding_mode=True)
                self.assertEqual((row["coding_status"], row["outcome"]), ("stopped", "timeout"))
                grader.assert_not_called()

    def test_runtime_failure_is_invalid_without_provider_details(self):
        with patch.object(self.e.h, "run_agent", side_effect=RuntimeError("sensitive provider response")), \
                patch.object(self.e.subprocess, "run") as grader:
            row = self.e.run_case(self.case, coding_mode=True)
        self.assertEqual((row["coding_status"], row["outcome"]), ("failed", "invalid"))
        self.assertNotIn("sensitive provider response", row["why"])
        grader.assert_not_called()

    def test_model_call_timeouts_remain_timeouts_after_executor_catches_them(self):
        errors = (TimeoutError("synthetic-sensitive-timeout"),
                  APITimeoutError(request=httpx.Request("POST", "http://127.0.0.1:9/v1")))
        for error in errors:
            with self.subTest(error=type(error).__name__), \
                    patch.object(self.e.h, "run_agent", side_effect=error), \
                    patch.object(self.e.subprocess, "run") as grader:
                row = self.e.run_case(self.case, coding_mode=True)
            self.assertEqual((row["coding_status"], row["outcome"]), ("failed", "timeout"))
            self.assertNotIn("synthetic-sensitive", row["why"])
            grader.assert_not_called()

    def test_dry_run_model_manifests_share_cases_and_budgets_without_execution(self):
        workspace = self.e.h.WORKSPACE
        workspace.mkdir()
        (workspace / "keep.txt").write_text("untouched")
        manifests = []
        for checkpoint in ("deepseek-ai/DeepSeek-V4-Flash-0731", "deepseek-ai/DeepSeek-V4.1-Flash-1017"):
            with patch.dict(os.environ, {"AGENT_EVAL_CHECKPOINT": checkpoint, "AGENT_EVAL_REVISION": "pinned-revision"}), \
                    patch.object(self.e, "run_case") as runner, redirect_stdout(StringIO()):
                manifest = self.e.main(str(ROOT / "evals" / "tasks.coding.jsonl"), repeats=3,
                                       effort="high", coding_mode=True, dry_run=True)
            runner.assert_not_called()
            self.assertEqual(manifest["planned_runs"], 30)
            self.assertEqual(manifest["metadata"]["declared_checkpoint"], checkpoint)
            self.assertEqual(manifest["metadata"]["declared_revision"], "pinned-revision")
            self.assertEqual(manifest["metadata"]["required_checks"], ["tests"])
            self.assertNotIn("pass_rate", manifest)
            manifests.append(manifest)
        for field in ("limits", "tasks_sha256", "delivery_sha256", "required_checks"):
            self.assertEqual(manifests[0]["metadata"][field], manifests[1]["metadata"][field])
        self.assertEqual(manifests[0]["case_ids"], manifests[1]["case_ids"])
        self.assertEqual((workspace / "keep.txt").read_text(), "untouched")
        self.assertFalse(self.e.h.TRACE_FILE.exists())

    def test_comparison_metadata_never_records_keys_or_arbitrary_extra_body(self):
        with patch.object(self.e.h, "API_KEY", "synthetic-private-key"), \
                patch.object(self.e.h, "EXTRA_BODY", {"private": "synthetic-private-value"}):
            settings = self.e.metadata(str(ROOT / "evals" / "tasks.coding.jsonl"), "high", True)
        self.assertNotIn("synthetic-private", json.dumps(settings))
        self.assertEqual(len(settings["extra_body_sha256"]), 64)

    def test_missing_gate_and_custom_tools_fail_before_case_execution(self):
        for tools in ([], ["run_shell"], ["git_push_pr"]):
            with self.subTest(tools=tools), patch.object(self.e, "run_case") as runner:
                with self.assertRaisesRegex(ValueError, "fixed tool grants"):
                    self.e.main(str(ROOT / "evals" / "tasks.coding.jsonl"), coding_mode=True, tools=tools)
                runner.assert_not_called()
        raw = json.loads(self.config.read_text())
        raw["gate"] = []
        self.config.write_text(json.dumps(raw))
        self.dt.register(str(self.config), checks_only=True)
        with patch.object(self.e, "run_case") as runner:
            with self.assertRaisesRegex(ValueError, "gate"):
                self.e.main(str(ROOT / "evals" / "tasks.coding.jsonl"), coding_mode=True)
            runner.assert_not_called()

    def test_cli_dry_run_requires_delivery_and_makes_no_model_calls(self):
        import mock_llm
        server, port = mock_llm.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        env = dict(os.environ, LLM_API_KEY="EMPTY", LLM_BASE_URL=f"http://127.0.0.1:{port}/v1",
                   AGENT_WORKSPACE=str(self.root / "cli-eval"), AGENT_TRACE=str(self.root / "cli-trace.jsonl"),
                   AGENT_CHECKPOINTS=str(self.root / "cli-checkpoints"),
                   NO_PROXY="localhost,.localhost,127.0.0.1,::1", no_proxy="localhost,.localhost,127.0.0.1,::1")
        command = [sys.executable, str(ROOT / "harness" / "run_evals.py"),
                   str(ROOT / "evals" / "tasks.coding.jsonl"), "3", "--coding", "--dry-run"]
        before = len(mock_llm.REQUESTS)
        missing = subprocess.run(command, env=env, capture_output=True, text=True, timeout=20)
        self.assertEqual(missing.returncode, 2)
        self.assertIn("--coding requires --delivery", missing.stderr)
        valid = subprocess.run(command + ["--delivery", str(ROOT / "evals" / "delivery.coding.json")],
                               env=env, capture_output=True, text=True, timeout=20)
        self.assertEqual(valid.returncode, 0, valid.stderr)
        manifest = json.loads(valid.stdout)
        self.assertTrue(manifest["dry_run"])
        self.assertEqual(manifest["planned_runs"], 30)
        self.assertEqual(manifest["metadata"]["executor"], "coding")
        self.assertEqual(manifest["metadata"]["required_checks"], ["tests"])
        self.assertEqual(len(mock_llm.REQUESTS), before)
        self.assertFalse(Path(env["AGENT_WORKSPACE"]).exists())
        self.assertFalse(Path(env["AGENT_TRACE"]).exists())


if __name__ == "__main__":
    unittest.main()
