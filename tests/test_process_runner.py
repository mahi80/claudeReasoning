from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "harness"))
import process_runner as runner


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
        self.assertLess(elapsed, 6, f"{ended}, over 4 s past its 2 s timeout")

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
        self.assertLess(elapsed, 5, f"{ended}, over 4 s past the 1 s timeout remaining() set")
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
            self.assertLess(elapsed, timeout + 4, f"{ended}, over 4 s past its {timeout} s timeout")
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
        # The child writes its pid and waits for 'go' before it prints. run() calls remaining()
        # while the child runs, and that takes a handle to the child before letting it go, so the
        # test can check that the child has exited by the time run() returns.
        code = ("import os, time; from pathlib import Path\n"
                "Path('pid.part').write_text(str(os.getpid())); os.replace('pid.part', 'pid')\n"
                "while not Path('go').exists(): time.sleep(0.01)\n"
                "while True: os.write(1, b'x'*8192)")
        child = []
        def remaining(cap):
            if not child and (self.cwd / "pid").exists():
                child.append(self.watch(int((self.cwd / "pid").read_text())))
                (self.cwd / "go").touch()
            return cap
        start = time.monotonic()
        with self.assertRaises(runner.OutputLimitExceeded):
            self.run_code(code, timeout=10, remaining=remaining)
        self.assertLess(time.monotonic() - start, 5)
        self.assert_exited(child[0])

    def test_cancel_callback_stops_a_running_process_tree(self):
        class Cancelled(RuntimeError):
            pass
        start = time.monotonic()
        def remaining(cap):
            if time.monotonic() - start > 0.3:
                raise Cancelled()
            return cap
        with self.assertRaises(Cancelled):
            self.run_code("import time; time.sleep(60)", timeout=60, remaining=remaining)
        self.assertLess(time.monotonic() - start, 5)


if __name__ == "__main__":
    unittest.main()
