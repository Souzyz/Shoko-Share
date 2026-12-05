"""Limits applied only inside an owned one-shot PDF worker."""
import os
import sys

_job = None


def deny_network() -> None:
    # Python's network operations are unnecessary for local PDF processing.
    # This is defense against incidental downloads, not a VM security claim.
    def audit(event, _args):
        if event in ("socket.connect", "socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr", "socket.bind"):
            raise PermissionError("PDF worker has no network access")
    sys.addaudithook(audit)


def limit_memory(megabytes: int) -> None:
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        size_t = ctypes.c_size_t
        class Basic(ctypes.Structure):
            _fields_ = [("process_time", ctypes.c_int64), ("job_time", ctypes.c_int64),
                ("flags", wintypes.DWORD), ("minimum_working_set", size_t), ("maximum_working_set", size_t),
                ("active_processes", wintypes.DWORD), ("affinity", size_t),
                ("priority", wintypes.DWORD), ("scheduling", wintypes.DWORD)]
        class IoCounters(ctypes.Structure):
            _fields_ = [(name, ctypes.c_uint64) for name in ("read_ops", "write_ops", "other_ops", "read_bytes", "write_bytes", "other_bytes")]
        class Extended(ctypes.Structure):
            _fields_ = [("basic", Basic), ("io", IoCounters), ("process_memory", size_t),
                ("job_memory", size_t), ("peak_process_memory", size_t), ("peak_job_memory", size_t)]
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
        kernel.CreateJobObjectW.restype = wintypes.HANDLE
        kernel.SetInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
        kernel.SetInformationJobObject.restype = wintypes.BOOL
        kernel.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
        kernel.AssignProcessToJobObject.restype = wintypes.BOOL
        kernel.GetCurrentProcess.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        global _job
        handle = kernel.CreateJobObjectW(None, None)
        info = Extended()
        info.basic.flags = 0x100  # JOB_OBJECT_LIMIT_PROCESS_MEMORY
        info.process_memory = megabytes * 1024 * 1024
        if not handle:
            raise OSError("PDF memory limit unavailable")
        if not kernel.SetInformationJobObject(handle, 9, ctypes.byref(info), ctypes.sizeof(info)) or not kernel.AssignProcessToJobObject(handle, kernel.GetCurrentProcess()):
            kernel.CloseHandle(handle)
            raise OSError("PDF memory limit unavailable")
        # Keep the job alive until this one-shot process exits.
        _job = handle
    elif sys.platform.startswith("linux"):
        import resource
        size = megabytes * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (size, size))
