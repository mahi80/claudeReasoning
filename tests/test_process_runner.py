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

    def assert_exited(self, child):
        """The process watch() was given has exited already: no grace period."""
        if os.name == "nt":
            self.assertEqual(kernel32().WaitForSingleObject(child, 0), 0,
                             "the child was still running when run() returned")
            return
        try:
            state = Path(f"/proc/{child}/stat").read_text().split(")", 1)[1].split()[0]
        except (FileNotFoundError, ProcessLookupError):
            return
        self.assertEqual(state, "Z", f"child {child} was still running when run() returned")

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
        # run()'s own timeout fires on time whether or not the interpreter has started by then.
        start = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired):
            self.run_code("import time; time.sleep(60)", timeout=1)
        self.assertLess(time.monotonic() - start, 5)

    def test_timeout_kills_descendants_holding_output_after_parent_exit(self):
        # The child starts a grandchild that inherits its output, writes the grandchild's pid and
        # exits. The grandchild keeps the output open, so only a timeout can end run(). remaining()
        # sets that timeout to 1 second from when the pid file appears. That leaves the child time
        # to exit, and a slow interpreter start cannot use it up before the grandchild exists.
        code = ("import os, subprocess, sys; from pathlib import Path\n"
                "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
                "Path('pid.part').write_text(str(p.pid)); os.replace('pid.part', 'pid')")
        started = []
        def remaining(cap):
            if not started and (self.cwd / "pid").exists():
                started.append(time.monotonic())
            return started[0] + 1 - time.monotonic() if started else cap
        with self.assertRaises(subprocess.TimeoutExpired):
            self.run_code(code, remaining=remaining)
        self.assertTrue(started, "run() timed out before the child wrote the grandchild's pid")
        self.assertLess(time.monotonic() - started[0], 5)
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
