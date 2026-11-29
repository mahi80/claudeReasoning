from __future__ import annotations

import ctypes
import os
import signal
import subprocess
import threading
import time

OUTPUT_LIMIT = 1024 * 1024


class OutputLimitExceeded(RuntimeError):
    pass


class WindowsJob:
    def __init__(self):
        from ctypes import wintypes as w
        class Limits(ctypes.Structure):
            _fields_ = [("process_time", ctypes.c_int64), ("job_time", ctypes.c_int64),
                        ("flags", w.DWORD), ("min_working_set", ctypes.c_size_t),
                        ("max_working_set", ctypes.c_size_t), ("active_processes", w.DWORD),
                        ("affinity", ctypes.c_size_t), ("priority", w.DWORD), ("scheduling", w.DWORD)]
        class Counters(ctypes.Structure):
            _fields_ = [(name, ctypes.c_uint64) for name in
                        ("read_ops", "write_ops", "other_ops", "read_bytes", "write_bytes", "other_bytes")]
        class Extended(ctypes.Structure):
            _fields_ = [("basic", Limits), ("io", Counters), ("process_memory", ctypes.c_size_t),
                        ("job_memory", ctypes.c_size_t), ("peak_process", ctypes.c_size_t),
                        ("peak_job", ctypes.c_size_t)]
        self.Extended = Extended
        self.api = ctypes.WinDLL("kernel32", use_last_error=True)
        self.api.CreateJobObjectW.argtypes = [ctypes.c_void_p, w.LPCWSTR]
        self.api.CreateJobObjectW.restype = w.HANDLE
        self.api.SetInformationJobObject.argtypes = [w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD]
        self.api.QueryInformationJobObject.argtypes = [w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD, ctypes.c_void_p]
        self.api.AssignProcessToJobObject.argtypes = [w.HANDLE, w.HANDLE]
        self.api.TerminateJobObject.argtypes = [w.HANDLE, w.UINT]
        self.api.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
        self.api.OpenProcess.restype = w.HANDLE
        self.api.IsProcessInJob.argtypes = [w.HANDLE, w.HANDLE, ctypes.POINTER(w.BOOL)]
        self.api.WaitForSingleObject.argtypes = [w.HANDLE, w.DWORD]
        self.api.WaitForSingleObject.restype = w.DWORD
        self.api.CloseHandle.argtypes = [w.HANDLE]
        self.handle = self.api.CreateJobObjectW(None, None)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        if not self.limit(0x2000):                     # kill every process in the job when it closes
            error = ctypes.WinError(ctypes.get_last_error())
            self.close()
            raise error

    def limit(self, flags, active_processes=0):
        info = self.Extended()
        info.basic.flags, info.basic.active_processes = flags, active_processes
        return self.api.SetInformationJobObject(self.handle, 9, ctypes.byref(info), ctypes.sizeof(info))

    def attach(self, process):
        if not self.api.AssignProcessToJobObject(self.handle, int(process._handle)):
            raise ctypes.WinError(ctypes.get_last_error())
        resume = ctypes.WinDLL("ntdll").NtResumeProcess
        resume.argtypes = [ctypes.c_void_p]
        resume.restype = ctypes.c_long
        if resume(int(process._handle)) != 0:
            raise OSError("Cannot resume sandboxed process")

    def members(self):
        """Handles to the processes in the job, opened while they still run, for close() to wait on.

        A limit of one active process comes first, so that no process can join the job after the
        list is read and be killed without a handle to wait on."""
        from ctypes import wintypes as w
        self.limit(0x2000 | 0x8, active_processes=1)
        count, handles = 64, []
        while True:
            class Ids(ctypes.Structure):
                _fields_ = [("assigned", w.DWORD), ("listed", w.DWORD), ("ids", ctypes.c_size_t * count)]
            ids = Ids()
            if self.api.QueryInformationJobObject(self.handle, 3, ctypes.byref(ids), ctypes.sizeof(ids), None):
                break
            if ctypes.get_last_error() != 234 or ids.assigned <= count:   # 234: ERROR_MORE_DATA
                return handles
            count = ids.assigned
        for pid in ids.ids[:ids.listed]:
            handle, inside = self.api.OpenProcess(0x101000, False, pid), w.BOOL()   # SYNCHRONIZE | query
            if handle and self.api.IsProcessInJob(handle, self.handle, ctypes.byref(inside)) and inside:
                handles.append(handle)
            elif handle:                               # it exited and another process got its pid
                self.api.CloseHandle(handle)
        return handles

    def close(self, wait=5):
        """Kill every process in the job and wait, up to `wait` seconds, until each one has exited.

        TerminateJobObject only starts the kill, and from then on the job neither lists nor counts
        the processes it is killing, though each keeps its handles (its working directory among
        them) until it has exited. Popen.kill() on such a process fails with access denied and sets
        returncode, so Popen.wait() returns at once. Hence the handles to wait on are taken first.
        """
        if self.handle:
            members = []
            try:
                members = self.members()
                self.api.TerminateJobObject(self.handle, 1)
                deadline = time.monotonic() + wait
                for member in members:
                    self.api.WaitForSingleObject(member, max(0, int((deadline - time.monotonic()) * 1000)))
            finally:
                for member in members:
                    self.api.CloseHandle(member)
                self.api.CloseHandle(self.handle)
                self.handle = None


def run(command, *, cwd, env, timeout, shell=False, remaining=None):
    job, process, reader = None, None, None
    output = bytearray()
    finished, overflow = threading.Event(), threading.Event()
    deadline = time.monotonic() + timeout
    try:
        options = {}
        if os.name == "nt":
            job = WindowsJob()
            # Suspension prevents descendants escaping before the process joins its kill-on-close job.
            options["creationflags"] = 0x4
        else:
            options["start_new_session"] = True
        process = subprocess.Popen(command, cwd=cwd, env=env, shell=shell, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0, **options)
        if job:
            job.attach(process)
        def pump():
            try:
                while block := process.stdout.read(8192):
                    left = OUTPUT_LIMIT - len(output)
                    output.extend(block[:left])
                    if len(block) > left:
                        overflow.set()
                        break
            finally:
                finished.set()
        reader = threading.Thread(target=pump, daemon=True)
        reader.start()
        while True:
            if overflow.is_set():
                raise OutputLimitExceeded(f"Command stopped: output exceeded {OUTPUT_LIMIT} bytes")
            if finished.is_set() and process.poll() is not None:
                return subprocess.CompletedProcess(command, process.returncode, output.decode(errors="replace"), "")
            left = deadline - time.monotonic()
            if remaining is not None:
                left = min(left, remaining(timeout))
            if left <= 0:
                raise subprocess.TimeoutExpired(command, timeout, output=bytes(output))
            time.sleep(min(0.05, left))
    finally:
        if job:
            job.close()
        elif process is not None:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        if process is not None:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=2)
        if reader is not None:
            reader.join(timeout=2)
            if not reader.is_alive():
                process.stdout.close()
        elif process is not None:
            process.stdout.close()
