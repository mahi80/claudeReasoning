from __future__ import annotations

import contextlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "harness"))
import process_runner as runner

# How long run() may take, past the moment it should stop, to notice that and clean up. The
# timeout bounds allow it past the timeout: run()'s own, counted from the call, or the one
# remaining() set. The output-limit and cancel bounds count from when a thread of the test saw
# the child's pid: after the child has started, which under load can take seconds, and before
# run() can have noticed anything. Raise it on a machine that is loaded far beyond its cores.
SLACK = float(os.environ.get("PROCESS_RUNNER_TEST_SLACK", "4"))

# How far apart run() may call remaining() in the output-limit and cancel tests, from the poll in
# which the test saw the child's pid on. run() polls every 0.05 s. Those tests' bounds count from
# the sighting, so how much of them a slow poll uses depends on when in it the pid was seen. The
# output-limit bound covers up to two polls, so each must take less than half of it.
POLL = SLACK / 2


def kernel32():
    import ctypes
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
    api.OpenProcess.restype = ctypes.c_void_p
    api.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    api.CloseHandle.argtypes = [ctypes.c_void_p]
    return api


class ProcessRunnerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="process-runner-")
        self.cwd = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def run_code(self, code, timeout=30, **options):
        # Under load the interpreter can take seconds to start, so the default timeout is only
        # there to stop a hung test. A test that needs a timeout to fire sets its own.
        return runner.run([sys.executable, "-I", "-c", code], cwd=self.cwd,
                          env=dict(os.environ), timeout=timeout, **options)

    def watch(self, pid):
        """What assert_exited() needs, taken while process `pid` still runs."""
        if os.name != "nt":
            return pid
        api = kernel32()
        handle = api.OpenProcess(0x100000, False, pid)          # SYNCHRONIZE
        self.assertTrue(handle, f"cannot open process {pid}")
        self.addCleanup(api.CloseHandle, handle)
        return handle

    def exited(self, child):
        """Whether the process watch() was given has exited by now."""
        if os.name == "nt":
            return kernel32().WaitForSingleObject(child, 0) == 0
        try:
            state = Path(f"/proc/{child}/stat").read_text().split(")", 1)[1].split()[0]
        except (FileNotFoundError, ProcessLookupError):
            return True
        return state == "Z"

    def assert_exited(self, child):
        """The process watch() was given has exited already: no grace period."""
        # On Windows watch() gives a handle, which would mean nothing in the message.
        which = "the child" if os.name == "nt" else f"child {child}"
        self.assertTrue(self.exited(child), f"{which} was still running when run() returned")

    def assert_child_stopped(self, pid):
        if os.name == "nt":
            api = kernel32()
            handle = api.OpenProcess(0x100000, False, pid)
            if handle:
                try:
                    self.assertEqual(api.WaitForSingleObject(handle, 1000), 0)
                finally:
                    api.CloseHandle(handle)
        else:
            status = Path(f"/proc/{pid}/stat")
            deadline = time.monotonic() + 1
            while True:
                try:
                    state = status.read_text().split(")", 1)[1].split()[0]
                except (FileNotFoundError, ProcessLookupError):
                    return
                if state == "Z":
                    return
                if time.monotonic() >= deadline:
                    self.fail(f"Child {pid} is still running: {state}")
                time.sleep(0.01)

    @contextlib.contextmanager
    def pid_seen(self, read=False):
        """While the block runs, a thread looks for the child's 'pid' every 10 ms, independently
        of run() and its calls to remaining(). The dict it yields gets 'at', the time.monotonic()
        when the thread found the file, and with read=True 'pid', the number in it, read before
        'at' is set. On Windows the new 'pid' may be held open for a moment, so a read that
        raises PermissionError is tried again, and the errors are kept in 'denied'."""
        seen, stop = {"denied": []}, threading.Event()
        def look():
            path = self.cwd / "pid"
            while not stop.wait(0.01):
                if not path.exists():
                    continue
                if read:
                    try:
                        seen["pid"] = int(path.read_text())
                    except PermissionError as error:
                        seen["denied"].append(error)
                        continue
                seen["at"] = time.monotonic()
                return
        thread = threading.Thread(target=look, daemon=True)
        thread.start()
        try:
            yield seen
        finally:
            stop.set()
            thread.join()

    def assert_polled(self, calls, at):
        """run() called remaining() at the times in `calls`, and the test saw the child's pid at
        `at`. From the last call before `at` on, or from the first call if none came before it,
        each call must come less than POLL s after the one before it. The tests act at the first
        call after `at` but never at run()'s first call, so this checks at least one whole poll:
        the one in which the pid was seen, or if it was seen before any call, the first one. So
        a slow poll fails whenever the pid was seen. Process creation comes before the first
        call, and the child's start runs beside the polls, so neither counts."""
        since = [t for t in calls if t < at][-1:] + [t for t in calls if t >= at]
        gap = max((later - earlier for earlier, later in zip(since, since[1:])), default=0)
        took = (f"run() took {gap:.3f} s between two calls of remaining(), from the poll in which"
                " the test saw the child's pid on")
        self.assertLess(gap, POLL, f"{took}, over {POLL:g} s")

    def test_success_and_nonzero_exit_return_output(self):
        done = self.run_code("import sys; print('out'); print('err', file=sys.stderr); sys.exit(3)")
        self.assertEqual(done.returncode, 3)
        self.assertIn("out", done.stdout)
        self.assertIn("err", done.stdout)

    def test_timeout_stops_a_process_that_runs_too_long(self):
        # run()'s own timeout fires on time whether or not the interpreter has started by then:
        # not early, and not long after. start is taken before run() sets its deadline, so load
        # can only make the run longer, never shorter than the timeout.
        start = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired):
            self.run_code("import time; time.sleep(60)", timeout=2)
        elapsed = time.monotonic() - start
        ended = f"run() ended {elapsed:.3f} s after the call"
        self.assertGreaterEqual(elapsed, 2, f"{ended}, before its 2 s timeout")
        self.assertLess(elapsed, 2 + SLACK, f"{ended}, over {SLACK:g} s past its 2 s timeout")

    def test_timeout_kills_descendants_holding_output_after_parent_exit(self):
        # The child starts a grandchild that inherits its output, writes their pids and waits for
        # 'go'. remaining() watches the child before letting it go, and sets the timeout to 1 second
        # from when it sees the child has exited. The grandchild keeps the output open, so only that
        # timeout can end run(), and the child has exited by then however slowly it starts or exits.
        code = ("import os, subprocess, sys, time; from pathlib import Path\n"
                "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
                "Path('pid.part').write_text(f'{p.pid} {os.getpid()} {os.getppid()}')\n"
                "os.replace('pid.part', 'pid')\n"
                "while not Path('go').exists(): time.sleep(0.01)")
        watched, exit_seen, denied = [], [], []
        def remaining(cap):
            if not watched and (self.cwd / "pid").exists():
                try:
                    _, child, parent = map(int, (self.cwd / "pid").read_text().split())
                except PermissionError as error:
                    # On Windows the new 'pid' may be held open for a moment: try next time.
                    denied.append(error)
                    return cap
                # A venv's python.exe on Windows is a launcher that runs the interpreter as its
                # child, so run() started the parent. Without a launcher the parent is this test.
                watched.extend(self.watch(pid) for pid in {child, parent} - {os.getpid()})
                (self.cwd / "go").touch()
            if watched and not exit_seen and all(map(self.exited, watched)):
                exit_seen.append(time.monotonic())
            return exit_seen[0] + 1 - time.monotonic() if exit_seen else cap
        with self.assertRaises(subprocess.TimeoutExpired):
            self.run_code(code, remaining=remaining)
        self.assertTrue(watched, "remaining() had not read 'pid' when run() timed out"
                        + (f"; {len(denied)} reads raised {denied[-1]}" if denied else ""))
        self.assertTrue(exit_seen, "remaining() had not seen the child exit when run() timed out")
        # remaining() returns <= 0 only a second after the exit it saw, so a run that ended
        # sooner was ended by something else. On a correct runner that can only be run_code()'s
        # 30-second timeout, if remaining() saw the exit more than 29 s after run() started.
        elapsed = time.monotonic() - exit_seen[0]
        ended = f"run() ended {elapsed:.3f} s after remaining() saw the child exit"
        self.assertGreaterEqual(elapsed, 1, f"{ended}, before the 1 s timeout remaining() set")
        self.assertLess(elapsed, 1 + SLACK,
                        f"{ended}, over {SLACK:g} s past the 1 s timeout remaining() set")
        self.assert_child_stopped(int((self.cwd / "pid").read_text().split()[0]))

    def test_timeout_fires_after_a_shell_exits_leaving_a_background_process_holding_output(self):
        # As with 'server &' or 'start /b ...' in run_shell: the shell starts a sleeper in the
        # background, which inherits its output, then echoes and exits. The sleeper keeps the
        # output open, so only run()'s own timeout can end run(), and it has to fire after the
        # shell, the process run() started, has exited. A shell echoes within milliseconds. If a
        # slow start kept it from echoing before the timeout, that run shows nothing about a parent
        # that has exited, so it is repeated with a longer timeout.
        sleeper = (f'"{sys.executable}" -I -c "import os, time; from pathlib import Path; '
                   "Path('pid.part').write_text(str(os.getpid())); os.replace('pid.part', 'pid'); "
                   'time.sleep(60)"')
        command = (f'start /b "" {sleeper} & echo parent-done' if os.name == "nt"
                   else f"{sleeper} & echo parent-done")
        for timeout in (2, 10):
            # The check after the loop is for the last attempt's sleeper, not an earlier one's.
            (self.cwd / "pid").unlink(missing_ok=True)
            # start is taken before run() sets its deadline, so a run shorter than the timeout
            # was ended by something else, such as the shell's exit.
            start = time.monotonic()
            with self.assertRaises(subprocess.TimeoutExpired) as caught:
                runner.run(command, shell=True, cwd=self.cwd, env=dict(os.environ),
                           timeout=timeout)
            elapsed = time.monotonic() - start
            ended = f"run() ended {elapsed:.3f} s after the call"
            self.assertGreaterEqual(elapsed, timeout, f"{ended}, before its {timeout} s timeout")
            self.assertLess(elapsed, timeout + SLACK,
                            f"{ended}, over {SLACK:g} s past its {timeout} s timeout")
            if b"parent-done" in caught.exception.output:
                break
        else:
            self.fail("'parent-done' was not in TimeoutExpired's output, even with timeout=10")
        # Under load the sleeper's interpreter may start after the timeout. If it was up in time,
        # it wrote its pid, and it must be gone now.
        if (self.cwd / "pid").exists():
            self.assert_child_stopped(int((self.cwd / "pid").read_text()))

    def test_normal_exit_also_cleans_background_descendants(self):
        code = "import subprocess,sys; from pathlib import Path; p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)'],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL); Path('pid').write_text(str(p.pid))"
        self.assertEqual(self.run_code(code).returncode, 0)
        self.assert_child_stopped(int((self.cwd / "pid").read_text()))

    def test_output_limit_stops_a_print_loop(self):
        # The child writes its pid and waits for 'go' before it prints. At its first call after a
        # thread of the test has read the pid, but never at run()'s first call, remaining() takes
        # a handle to the child and lets it go, so the test can check that the child has exited
        # by the time run() returns. The bound counts from the read, so the child's start, however
        # slow, does not count. It covers the time to that call, the poll that sees the overflow
        # and the cleanup: up to two polls, but one if the read came late in its poll. So
        # assert_polled() checks the polls themselves.
        code = ("import os, time; from pathlib import Path\n"
                "Path('pid.part').write_text(str(os.getpid())); os.replace('pid.part', 'pid')\n"
                "while not Path('go').exists(): time.sleep(0.01)\n"
                "while True: os.write(1, b'x'*8192)")
        child, calls = [], []
        def remaining(cap):
            go = bool(calls) and not child and "at" in seen
            calls.append(time.monotonic())
            if go:
                child.append(self.watch(seen["pid"]))
                (self.cwd / "go").touch()
            return cap
        with self.pid_seen(read=True) as seen, self.assertRaises(runner.OutputLimitExceeded):
            try:
                self.run_code(code, remaining=remaining)
            except subprocess.TimeoutExpired:
                if "at" not in seen:
                    denied = seen["denied"]
                    self.fail("the test had not read 'pid' when run() timed out"
                              + (f"; {len(denied)} reads raised {denied[-1]}" if denied else ""))
                raise
        self.assert_polled(calls, seen["at"])
        elapsed = time.monotonic() - seen["at"]
        ended = f"run() ended {elapsed:.3f} s after the test read the child's pid"
        self.assertLess(elapsed, SLACK, f"{ended}, over {SLACK:g} s")
        self.assert_exited(child[0])

    def test_cancel_callback_stops_a_running_process_tree(self):
        # The cancel falls due when a thread of the test sees that the child has written its pid,
        # so the child's start, however slow, does not count. remaining() raises at its first call
        # after that, but never at run()'s first call, and the bound counts from when the cancel
        # fell due, so it covers how soon run() asks remaining() as well as its cleanup. How soon
        # that is depends on when in its poll the cancel fell due, so assert_polled() checks the
        # polls themselves.
        class Cancelled(RuntimeError):
            pass
        code = ("import os, time; from pathlib import Path\n"
                "Path('pid.part').write_text(str(os.getpid())); os.replace('pid.part', 'pid')\n"
                "time.sleep(60)")
        calls = []
        def remaining(cap):
            cancel = bool(calls) and "at" in due
            calls.append(time.monotonic())
            if cancel:
                raise Cancelled()
            return cap
        with self.pid_seen() as due, self.assertRaises(Cancelled):
            try:
                self.run_code(code, remaining=remaining)
            except subprocess.TimeoutExpired:
                if "at" not in due:
                    self.fail("the child had not written 'pid' when run() timed out")
                raise
        self.assert_polled(calls, due["at"])
        elapsed = time.monotonic() - due["at"]
        ended = (f"run() ended {elapsed:.3f} s after the cancel fell due, when the test saw"
                 " the child's pid")
        self.assertLess(elapsed, SLACK, f"{ended}, over {SLACK:g} s")


if __name__ == "__main__":
    unittest.main()
