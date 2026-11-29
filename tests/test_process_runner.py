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


class ProcessRunnerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="process-runner-")
        self.cwd = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def run_code(self, code, timeout=1, **options):
        return runner.run([sys.executable, "-I", "-c", code], cwd=self.cwd,
                          env=dict(os.environ), timeout=timeout, **options)

    def assert_child_stopped(self, pid):
        if os.name == "nt":
            import ctypes
            api = ctypes.WinDLL("kernel32", use_last_error=True)
            api.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
            api.OpenProcess.restype = ctypes.c_void_p
            api.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
            api.CloseHandle.argtypes = [ctypes.c_void_p]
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

    def test_timeout_kills_descendants_holding_output_after_parent_exit(self):
        code = "import subprocess,sys; from pathlib import Path; p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)']); Path('pid').write_text(str(p.pid))"
        start = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired):
            self.run_code(code)
        self.assertLess(time.monotonic() - start, 5)
        self.assert_child_stopped(int((self.cwd / "pid").read_text()))

    def test_normal_exit_also_cleans_background_descendants(self):
        code = "import subprocess,sys; from pathlib import Path; p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)'],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL); Path('pid').write_text(str(p.pid))"
        self.assertEqual(self.run_code(code).returncode, 0)
        self.assert_child_stopped(int((self.cwd / "pid").read_text()))

    def test_output_limit_stops_a_print_loop(self):
        start = time.monotonic()
        with self.assertRaises(runner.OutputLimitExceeded):
            self.run_code("import os;\nwhile True: os.write(1, b'x'*8192)", timeout=10)
        self.assertLess(time.monotonic() - start, 5)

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
