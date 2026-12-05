"""Objetos de trabajo (Job Objects) de Windows por ctypes.

Un `Job` agrupa un proceso y todos sus descendientes: cerrarlo o terminarlo
mata el árbol completo, aunque un hijo se haya desentendido del padre. El
gestor de procesos crea cada hijo suspendido (CREATE_SUSPENDED), lo asigna a
un Job nuevo con JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE y solo entonces lo
reanuda, así ningún nieto puede nacer fuera del Job. El Job no lleva
JOB_OBJECT_LIMIT_BREAKAWAY_OK ni SILENT_BREAKAWAY_OK: un descendiente que
pide CREATE_BREAKAWAY_FROM_JOB recibe «acceso denegado». Su HANDLE no es
heredable.

Aun así, hay procesos que nacen fuera del Job aunque los pida uno de dentro
(alias de ejecución de apps de `WindowsApps`, activaciones de paquetes con el
padre suplantado). `ProcessTree` los sigue por la cadena de padres y los
termina junto con el Job.

El módulo se importa en cualquier plataforma; las funciones y la clase lanzan
`HandsError("unavailable_platform")` fuera de Windows. Todas las firmas de
ctypes declaran `argtypes`/`restype` para 64 bits (los HANDLE son punteros).
"""

from __future__ import annotations

import contextlib
import ctypes
import os
import threading
import time
from typing import Any

from asuna.hands.models import HandsError

JOB_OBJECT_LIMIT_DIE_ON_UNHANDLED_EXCEPTION = 0x00000400
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
# Nunca se activan: con ellas un hijo podría crear procesos fuera del Job
# (CREATE_BREAKAWAY_FROM_JOB) o todos sus hijos nacerían fuera.
JOB_OBJECT_LIMIT_BREAKAWAY_OK = 0x00000800
JOB_OBJECT_LIMIT_SILENT_BREAKAWAY_OK = 0x00001000
JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION = 1
JOB_OBJECT_BASIC_PROCESS_ID_LIST = 3
JOB_OBJECT_ASSOCIATE_COMPLETION_PORT = 7
JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
JOB_OBJECT_MSG_NEW_PROCESS = 6

PROCESS_TERMINATE = 0x0001
PROCESS_SET_QUOTA = 0x0100
PROCESS_SUSPEND_RESUME = 0x0800
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
SYNCHRONIZE = 0x00100000
# Lo mínimo para asignar a un Job, reanudar, esperar y consultar el código.
PROCESS_JOB_ACCESS = (PROCESS_TERMINATE | PROCESS_SET_QUOTA | PROCESS_SUSPEND_RESUME
                      | PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE)

STILL_ACTIVE = 259
WAIT_OBJECT_0 = 0x00000000
WAIT_TIMEOUT = 0x00000102
ERROR_INVALID_PARAMETER = 87
ERROR_MORE_DATA = 234
ERROR_ACCESS_DENIED = 5


class _BasicLimit(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", ctypes.c_uint32),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", ctypes.c_uint32),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", ctypes.c_uint32),
        ("SchedulingClass", ctypes.c_uint32),
    ]


class _IoCounters(ctypes.Structure):
    _fields_ = [(name, ctypes.c_uint64) for name in (
        "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
        "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]


class _ExtendedLimit(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _BasicLimit),
        ("IoInfo", _IoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class _BasicAccounting(ctypes.Structure):
    _fields_ = [
        ("TotalUserTime", ctypes.c_int64),
        ("TotalKernelTime", ctypes.c_int64),
        ("ThisPeriodTotalUserTime", ctypes.c_int64),
        ("ThisPeriodTotalKernelTime", ctypes.c_int64),
        ("TotalPageFaultCount", ctypes.c_uint32),
        ("TotalProcesses", ctypes.c_uint32),
        ("ActiveProcesses", ctypes.c_uint32),
        ("TotalTerminatedProcesses", ctypes.c_uint32),
    ]


def _pid_list_type(capacity: int) -> type[ctypes.Structure]:
    class _PidList(ctypes.Structure):
        _fields_ = [
            ("NumberOfAssignedProcesses", ctypes.c_uint32),
            ("NumberOfProcessIdsInList", ctypes.c_uint32),
            ("ProcessIdList", ctypes.c_size_t * capacity),
        ]
    return _PidList


class _ProcessEntry32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", ctypes.c_uint32),
        ("cntUsage", ctypes.c_uint32),
        ("th32ProcessID", ctypes.c_uint32),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", ctypes.c_uint32),
        ("cntThreads", ctypes.c_uint32),
        ("th32ParentProcessID", ctypes.c_uint32),
        ("pcPriClassBase", ctypes.c_int32),
        ("dwFlags", ctypes.c_uint32),
        ("szExeFile", ctypes.c_wchar * 260),
    ]


class _ProcessBasicInformation(ctypes.Structure):
    _fields_ = [
        ("ExitStatus", ctypes.c_int32),
        ("PebBaseAddress", ctypes.c_void_p),
        ("AffinityMask", ctypes.c_size_t),
        ("BasePriority", ctypes.c_int32),
        ("UniqueProcessId", ctypes.c_size_t),
        ("InheritedFromUniqueProcessId", ctypes.c_size_t),
    ]


class _AssociateCompletionPort(ctypes.Structure):
    _fields_ = [("CompletionKey", ctypes.c_void_p), ("CompletionPort", ctypes.c_void_p)]


class _Api:
    """Prototipos de kernel32/ntdll cargados una sola vez."""

    def __init__(self) -> None:
        from ctypes import wintypes

        k = ctypes.WinDLL("kernel32", use_last_error=True)
        nt = ctypes.WinDLL("ntdll")
        handle = wintypes.HANDLE
        k.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
        k.CreateJobObjectW.restype = handle
        k.SetInformationJobObject.argtypes = (handle, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
        k.SetInformationJobObject.restype = wintypes.BOOL
        k.QueryInformationJobObject.argtypes = (handle, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
                                                ctypes.POINTER(wintypes.DWORD))
        k.QueryInformationJobObject.restype = wintypes.BOOL
        k.AssignProcessToJobObject.argtypes = (handle, handle)
        k.AssignProcessToJobObject.restype = wintypes.BOOL
        k.TerminateJobObject.argtypes = (handle, wintypes.UINT)
        k.TerminateJobObject.restype = wintypes.BOOL
        k.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        k.OpenProcess.restype = handle
        k.CloseHandle.argtypes = (handle,)
        k.CloseHandle.restype = wintypes.BOOL
        k.TerminateProcess.argtypes = (handle, wintypes.UINT)
        k.TerminateProcess.restype = wintypes.BOOL
        k.WaitForSingleObject.argtypes = (handle, wintypes.DWORD)
        k.WaitForSingleObject.restype = wintypes.DWORD
        k.GetExitCodeProcess.argtypes = (handle, ctypes.POINTER(wintypes.DWORD))
        k.GetExitCodeProcess.restype = wintypes.BOOL
        k.IsProcessInJob.argtypes = (handle, handle, ctypes.POINTER(wintypes.BOOL))
        k.IsProcessInJob.restype = wintypes.BOOL
        k.CreateToolhelp32Snapshot.argtypes = (wintypes.DWORD, wintypes.DWORD)
        k.CreateToolhelp32Snapshot.restype = handle
        k.Process32FirstW.argtypes = (handle, ctypes.POINTER(_ProcessEntry32W))
        k.Process32FirstW.restype = wintypes.BOOL
        k.Process32NextW.argtypes = (handle, ctypes.POINTER(_ProcessEntry32W))
        k.Process32NextW.restype = wintypes.BOOL
        k.GetProcessTimes.argtypes = (handle, ctypes.POINTER(ctypes.c_uint64), ctypes.POINTER(ctypes.c_uint64),
                                      ctypes.POINTER(ctypes.c_uint64), ctypes.POINTER(ctypes.c_uint64))
        k.GetProcessTimes.restype = wintypes.BOOL
        k.CreateIoCompletionPort.argtypes = (handle, handle, ctypes.c_size_t, wintypes.DWORD)
        k.CreateIoCompletionPort.restype = handle
        k.GetQueuedCompletionStatus.argtypes = (handle, ctypes.POINTER(wintypes.DWORD),
                                                ctypes.POINTER(ctypes.c_size_t),
                                                ctypes.POINTER(ctypes.c_void_p), wintypes.DWORD)
        k.GetQueuedCompletionStatus.restype = wintypes.BOOL
        k.PostQueuedCompletionStatus.argtypes = (handle, wintypes.DWORD, ctypes.c_size_t, ctypes.c_void_p)
        k.PostQueuedCompletionStatus.restype = wintypes.BOOL
        nt.NtResumeProcess.argtypes = (handle,)
        nt.NtResumeProcess.restype = ctypes.c_long
        nt.NtSuspendProcess.argtypes = (handle,)
        nt.NtSuspendProcess.restype = ctypes.c_long
        nt.NtQueryInformationProcess.argtypes = (handle, ctypes.c_int, ctypes.c_void_p, ctypes.c_ulong,
                                                 ctypes.POINTER(ctypes.c_ulong))
        nt.NtQueryInformationProcess.restype = ctypes.c_long
        self.k = k
        self.nt = nt
        self.wintypes = wintypes


_API: _Api | None = None
_API_LOCK = threading.Lock()
# Se lee en cada llamada (las pruebas lo cambian para simular otra plataforma).
_PLATFORM = os.name


def available() -> bool:
    return _PLATFORM == "nt"


def _api() -> _Api:
    global _API
    if _PLATFORM != "nt":
        raise HandsError("unavailable_platform", "los Job Objects solo existen en Windows")
    with _API_LOCK:
        if _API is None:
            _API = _Api()
        return _API


def _fail(message: str, *, attempted: bool = False, code: str = "process_failed") -> HandsError:
    return HandsError(code, message, attempted=attempted, detail={"winerror": ctypes.get_last_error()})


def open_process(pid: int, access: int = PROCESS_JOB_ACCESS) -> int:
    """Abre un proceso por pid y devuelve su HANDLE (entero). `not_found` si
    el proceso ya no existe."""
    api = _api()
    handle = api.k.OpenProcess(access, False, int(pid))
    if not handle:
        error = ctypes.get_last_error()
        code = "not_found" if error == ERROR_INVALID_PARAMETER else "process_failed"
        raise HandsError(code, "no se pudo abrir el proceso", detail={"winerror": error})
    return int(handle)


def close_handle(handle: int | None) -> None:
    if handle:
        _api().k.CloseHandle(handle)


def resume_process(process_handle: int) -> None:
    """Reanuda todos los hilos de un proceso creado con CREATE_SUSPENDED."""
    status = _api().nt.NtResumeProcess(process_handle)
    if status != 0:
        raise HandsError("process_failed", "no se pudo reanudar el proceso",
                         detail={"ntstatus": status & 0xFFFFFFFF})


def terminate_process(process_handle: int, exit_code: int = 1) -> bool:
    return bool(_api().k.TerminateProcess(process_handle, exit_code))


def wait_process(process_handle: int, timeout_ms: int = 0) -> bool:
    """True si el proceso ya terminó (espera como mucho `timeout_ms`)."""
    result = _api().k.WaitForSingleObject(process_handle, max(0, int(timeout_ms)))
    return result == WAIT_OBJECT_0


def exit_code(process_handle: int) -> int | None:
    """Código de salida, o None si sigue vivo."""
    api = _api()
    if not wait_process(process_handle, 0):
        return None
    code = api.wintypes.DWORD(0)
    if not api.k.GetExitCodeProcess(process_handle, ctypes.byref(code)):
        return None
    return int(code.value)


def wait_handles(handles: list[int], timeout_s: float) -> bool:
    """Espera a que todos los procesos salgan (plazo total) y CIERRA los
    HANDLEs pase lo que pase. Bloquea: llámese desde un hilo."""
    try:
        deadline = time.monotonic() + max(0.0, timeout_s)
        exited = True
        for handle in handles:
            remaining_ms = int(max(0.0, deadline - time.monotonic()) * 1000)
            if not wait_process(handle, remaining_ms):
                exited = False
        return exited
    finally:
        for handle in handles:
            close_handle(handle)


TH32CS_SNAPPROCESS = 0x00000002
_INVALID_HANDLE = ctypes.c_void_p(-1).value


def process_table() -> list[tuple[int, int]]:
    """(pid, pid del padre) de todos los procesos de la máquina, por
    Toolhelp32. El pid del padre puede ser de un proceso que ya murió (y cuyo
    pid se reutilizó): quien lo use debe comprobar identidad y orden de
    creación. Bloquea (pocos ms): llámese desde un hilo."""
    api = _api()
    snapshot = api.k.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snapshot or snapshot == _INVALID_HANDLE:
        raise _fail("no se pudo leer la tabla de procesos")
    rows: list[tuple[int, int]] = []
    try:
        entry = _ProcessEntry32W()
        entry.dwSize = ctypes.sizeof(entry)
        ok = api.k.Process32FirstW(snapshot, ctypes.byref(entry))
        while ok:
            rows.append((int(entry.th32ProcessID), int(entry.th32ParentProcessID)))
            ok = api.k.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        api.k.CloseHandle(snapshot)
    return rows


def creation_time(process_handle: int) -> int:
    """Instante de creación (FILETIME, unidades de 100 ns)."""
    api = _api()
    created, exited, kernel, user = (ctypes.c_uint64() for _ in range(4))
    if not api.k.GetProcessTimes(process_handle, ctypes.byref(created), ctypes.byref(exited),
                                 ctypes.byref(kernel), ctypes.byref(user)):
        raise _fail("no se pudo leer el instante de creación del proceso")
    return int(created.value)


def parent_pid(process_handle: int) -> int:
    """Pid del padre según el propio proceso (el que se usó al crearlo,
    incluido un padre asignado con PROC_THREAD_ATTRIBUTE_PARENT_PROCESS)."""
    api = _api()
    info = _ProcessBasicInformation()
    status = api.nt.NtQueryInformationProcess(process_handle, 0, ctypes.byref(info), ctypes.sizeof(info), None)
    if status != 0:
        raise HandsError("process_failed", "no se pudo leer el padre del proceso",
                         detail={"ntstatus": status & 0xFFFFFFFF})
    return int(info.InheritedFromUniqueProcessId)


def pid_alive(pid: int) -> bool:
    """True si existe un proceso vivo con ese pid (mejor esfuerzo: un pid
    puede reutilizarse; para identidad fuerte conserva un HANDLE)."""
    api = _api()
    handle = api.k.OpenProcess(SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return ctypes.get_last_error() == ERROR_ACCESS_DENIED
    try:
        return not wait_process(int(handle), 0)
    finally:
        api.k.CloseHandle(handle)


class Job:
    """Un Job Object con JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE (por defecto).

    Semántica de administrador de contexto: al salir se cierra el HANDLE, lo
    que termina cualquier proceso que siga dentro. `terminate()` mata el
    árbol sin cerrar el Job (se puede seguir consultando)."""

    def __init__(self, *, kill_on_close: bool = True) -> None:
        api = _api()
        self._lock = threading.Lock()
        self._handle: int | None = None
        handle = api.k.CreateJobObjectW(None, None)
        if not handle:
            raise _fail("no se pudo crear el objeto de trabajo")
        info = _ExtendedLimit()
        flags = JOB_OBJECT_LIMIT_DIE_ON_UNHANDLED_EXCEPTION
        if kill_on_close:
            flags |= JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        info.BasicLimitInformation.LimitFlags = flags
        if not api.k.SetInformationJobObject(handle, JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                                             ctypes.byref(info), ctypes.sizeof(info)):
            error = _fail("no se pudo configurar el objeto de trabajo")
            api.k.CloseHandle(handle)
            raise error
        self._handle = int(handle)
        self.kill_on_close = kill_on_close

    @property
    def closed(self) -> bool:
        return self._handle is None

    @property
    def handle(self) -> int:
        if self._handle is None:
            raise HandsError("target_gone", "el objeto de trabajo ya está cerrado")
        return self._handle

    def assign(self, process_handle: int) -> None:
        """Mete un proceso (idealmente suspendido) en el Job."""
        api = _api()
        with self._lock:
            if self._handle is None:
                raise HandsError("target_gone", "el objeto de trabajo ya está cerrado")
            if not api.k.AssignProcessToJobObject(self._handle, process_handle):
                raise _fail("no se pudo asignar el proceso al objeto de trabajo")

    def set_completion_port(self, port_handle: int, key: int = 1) -> None:
        """Asocia un puerto de finalización: Windows avisa en él de cada
        proceso nuevo del Job (JOB_OBJECT_MSG_NEW_PROCESS) en cuanto nace."""
        api = _api()
        info = _AssociateCompletionPort(key, port_handle)
        with self._lock:
            if self._handle is None:
                raise HandsError("target_gone", "el objeto de trabajo ya está cerrado")
            if not api.k.SetInformationJobObject(self._handle, JOB_OBJECT_ASSOCIATE_COMPLETION_PORT,
                                                 ctypes.byref(info), ctypes.sizeof(info)):
                raise _fail("no se pudo asociar el puerto de avisos al objeto de trabajo")

    def contains(self, process_handle: int) -> bool:
        api = _api()
        result = api.wintypes.BOOL(False)
        with self._lock:
            if self._handle is None:
                return False
            if not api.k.IsProcessInJob(process_handle, self._handle, ctypes.byref(result)):
                raise _fail("no se pudo consultar el objeto de trabajo")
        return bool(result.value)

    def terminate(self, exit_code: int = 1) -> bool:
        """Termina todos los procesos del Job. False si ya estaba cerrado o
        Windows rechazó la llamada."""
        api = _api()
        with self._lock:
            if self._handle is None:
                return False
            return bool(api.k.TerminateJobObject(self._handle, exit_code))

    def member_handles(self) -> list[int]:
        """HANDLEs (SYNCHRONIZE) de los procesos que hoy están en el Job.

        Hay que tomarlos ANTES de terminar: `ActiveProcesses` y la lista de
        pids se vacían en cuanto empieza la terminación, cuando los procesos
        todavía no están señalados. Cada pid se confirma con IsProcessInJob
        (un pid reutilizado no entra). Quien llama cierra los HANDLEs (p. ej.
        con `wait_handles`)."""
        handles: list[int] = []
        for pid in self.pids():
            try:
                handle = open_process(pid, SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION)
            except HandsError:
                continue  # ya salió
            try:
                member = self.contains(handle)
            except HandsError:
                member = False
            if member:
                handles.append(handle)
            else:
                close_handle(handle)
        return handles

    def terminate_and_wait(self, exit_code: int = 1, timeout_s: float = 5.0) -> bool:
        """Termina el árbol y ESPERA a que cada proceso haya salido de verdad.
        Bloquea hasta `timeout_s` (llámese desde un hilo). True solo si todos
        salieron y el Job quedó vacío."""
        handles = self.member_handles()
        self.terminate(exit_code)
        return wait_handles(handles, timeout_s) and self.active_processes() == 0

    def limit_flags(self) -> int:
        """Banderas de límite vigentes (para comprobar que el Job mata al
        cerrarse y que no admite escapes)."""
        api = _api()
        info = _ExtendedLimit()
        with self._lock:
            if self._handle is None:
                raise HandsError("target_gone", "el objeto de trabajo ya está cerrado")
            if not api.k.QueryInformationJobObject(self._handle, JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                                                   ctypes.byref(info), ctypes.sizeof(info), None):
                raise _fail("no se pudo consultar el objeto de trabajo")
        return int(info.BasicLimitInformation.LimitFlags)

    def active_processes(self) -> int:
        api = _api()
        info = _BasicAccounting()
        with self._lock:
            if self._handle is None:
                return 0
            if not api.k.QueryInformationJobObject(self._handle, JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION,
                                                   ctypes.byref(info), ctypes.sizeof(info), None):
                raise _fail("no se pudo consultar el objeto de trabajo")
        return int(info.ActiveProcesses)

    def pids(self) -> tuple[int, ...]:
        api = _api()
        capacity = 64
        for _ in range(6):
            buffer = _pid_list_type(capacity)()
            with self._lock:
                if self._handle is None:
                    return ()
                ok = api.k.QueryInformationJobObject(self._handle, JOB_OBJECT_BASIC_PROCESS_ID_LIST,
                                                     ctypes.byref(buffer), ctypes.sizeof(buffer), None)
            if ok:
                count = min(int(buffer.NumberOfProcessIdsInList), capacity)
                return tuple(int(buffer.ProcessIdList[i]) for i in range(count))
            if ctypes.get_last_error() != ERROR_MORE_DATA:
                raise _fail("no se pudo listar los procesos del objeto de trabajo")
            capacity = max(capacity * 2, int(buffer.NumberOfAssignedProcesses) + 16)
        raise HandsError("process_failed", "la lista de procesos no se estabilizó")

    def close(self) -> None:
        """Cierra el HANDLE (con kill-on-close, mata lo que quede). Idempotente."""
        with self._lock:
            handle, self._handle = self._handle, None
        if handle is not None:
            _api().k.CloseHandle(handle)

    def __enter__(self) -> "Job":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def __del__(self) -> None:  # red de seguridad: nunca dejar un Job abierto
        try:
            self.close()
        except Exception:  # noqa: BLE001
            pass

    def __repr__(self) -> str:
        return f"Job(closed={self.closed}, kill_on_close={getattr(self, 'kill_on_close', None)})"


# --- Árbol de procesos: el Job más lo que se le escapa ---------------------------

TRACK_ACCESS = PROCESS_TERMINATE | PROCESS_SET_QUOTA | SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION
TREE_REFRESH_S = 0.5
KILL_ROUNDS = 3


class _Tracked:
    __slots__ = ("handle", "created", "in_job")

    def __init__(self, handle: int, created: int, in_job: bool) -> None:
        self.handle = handle
        self.created = created
        self.in_job = in_job


class ProcessTree:
    """Árbol de procesos de un Job, incluidos los descendientes que NO quedan
    dentro del Job.

    Algunos procesos nacen fuera del Job aunque los cree un proceso de
    dentro: un alias de ejecución de apps (p. ej. `WindowsApps\\python.exe`
    del instalador de Python, `wt.exe`) es un punto de reanálisis
    IO_REPARSE_TAG_APPEXECLINK que activa un paquete; el proceso resultante
    nace con el padre suplantado (el pid de quien lo pidió) pero fuera de la
    jerarquía de Jobs, y sus propios hijos también. `CREATE_BREAKAWAY_FROM_JOB`
    no interviene, así que el Job no lo puede impedir. Para no perderlos:

    - cada proceso que entra al Job se rastrea en cuanto nace (aviso
      JOB_OBJECT_MSG_NEW_PROCESS por un puerto de finalización), además del
      proceso raíz y de los pids que el Job liste;
    - cada `TREE_REFRESH_S` (y antes de listar, medir puertos o terminar) se
      recorre la tabla de procesos y se rastrea todo proceso cuyo padre esté
      rastreado, si su padre real (NtQueryInformationProcess) es ese pid y
      nació después que él;
    - de cada proceso rastreado se conserva un HANDLE: su pid no se puede
      reutilizar mientras tanto, así que la cadena de padres es fiable;
    - a cada escapado se le intenta meter en el Job (si su propio Job lo
      impide, se le termina uno por uno con TerminateProcess).

    Nunca rastrea al proceso de Shoko ni a procesos creados antes que su
    padre. Límite: un proceso del árbol que crea otro con un padre ajeno
    (p. ej. el explorador del usuario) o por un servicio (WMI, COM, Programador de
    tareas) no queda ligado por la cadena de padres."""

    def __init__(self, job: Job, root_pid: int, *, refresh_s: float = TREE_REFRESH_S) -> None:
        api = _api()
        self._job = job
        self._lock = threading.RLock()
        self._tracked: dict[int, _Tracked] = {}
        self._closed = False
        self._self_pid = os.getpid()
        self._refresh_s = refresh_s
        self._stop = threading.Event()
        self._port: int | None = None
        with self._lock:
            if not self._track(root_pid):
                raise HandsError("process_failed", "no se pudo rastrear el proceso raíz")
        port = api.k.CreateIoCompletionPort(ctypes.c_void_p(_INVALID_HANDLE), None, 0, 1)
        if port:
            try:
                job.set_completion_port(int(port))
                self._port = int(port)
            except HandsError:
                api.k.CloseHandle(port)  # sin avisos: queda el recorrido periódico
        self._thread = threading.Thread(target=self._watch, daemon=True, name=f"shoko-terminal-tree-{root_pid}")
        self._thread.start()

    # --- internos (con self._lock tomado) ---------------------------------------
    def _track(self, pid: int, via: int | None = None) -> bool:
        """Rastrea `pid`. Sin `via`: debe estar en el Job. Con `via`: debe ser
        hijo verificado del proceso rastreado `via` y nacido después."""
        if pid in self._tracked or pid in (0, 4, self._self_pid):
            return False
        try:
            handle = open_process(pid, TRACK_ACCESS)
        except HandsError:
            return False
        try:
            created = creation_time(handle)
            if via is None:
                in_job = self._job.contains(handle)
                if not in_job:
                    close_handle(handle)  # el pid ya es de otro proceso
                    return False
            else:
                parent = self._tracked.get(via)
                if parent is None or parent_pid(handle) != via or created < parent.created:
                    close_handle(handle)
                    return False
                in_job = self._job.contains(handle)
                if not in_job:
                    try:
                        self._job.assign(handle)  # si su propio Job lo permite, kill-on-close lo cubre
                        in_job = self._job.contains(handle)
                    except HandsError:
                        in_job = False
        except HandsError:
            close_handle(handle)
            return False
        self._tracked[pid] = _Tracked(handle, created, in_job)
        return True

    def _extinct(self) -> bool:
        with self._lock:
            if self._tracked:
                return False
        try:
            return self._job.closed or self._job.active_processes() == 0
        except HandsError:
            return False

    def _prune(self) -> None:
        for pid, tracked in list(self._tracked.items()):
            if wait_process(tracked.handle, 0):
                close_handle(tracked.handle)
                del self._tracked[pid]

    def _watch(self) -> None:
        api = _api()
        wintypes = api.wintypes
        next_refresh = time.monotonic() + self._refresh_s
        try:
            while not self._stop.is_set():
                timeout_ms = int(max(0.0, next_refresh - time.monotonic()) * 1000)
                if self._port is not None:
                    message = wintypes.DWORD(0)
                    key = ctypes.c_size_t(0)
                    value = ctypes.c_void_p(None)
                    ok = api.k.GetQueuedCompletionStatus(self._port, ctypes.byref(message), ctypes.byref(key),
                                                         ctypes.byref(value), timeout_ms)
                    if ok and message.value == JOB_OBJECT_MSG_NEW_PROCESS and value.value:
                        with self._lock:
                            if not self._closed:
                                self._track(int(value.value))
                        continue
                else:
                    self._stop.wait(timeout_ms / 1000)
                if self._stop.is_set():
                    break
                if time.monotonic() >= next_refresh:
                    try:
                        self.refresh()
                    except Exception:  # noqa: BLE001 - el siguiente recorrido lo reintenta
                        pass
                    if self._extinct():
                        break  # todo el árbol salió: ya nadie puede crear procesos
                    next_refresh = time.monotonic() + self._refresh_s
        finally:
            port, self._port = self._port, None
            if port is not None:
                api.k.CloseHandle(port)  # solo este hilo lo usa y lo cierra

    # --- API ------------------------------------------------------------------------
    @property
    def closed(self) -> bool:
        return self._closed

    def refresh(self) -> None:
        """Rastrea miembros nuevos del Job y descendientes escapados; suelta
        los que ya salieron. Bloquea (pocos ms)."""
        if self._closed:
            return
        try:
            table: list[tuple[int, int]] | None = process_table()
        except HandsError:
            table = None
        with self._lock:
            if self._closed:
                return
            try:
                members = self._job.pids() if not self._job.closed else ()
            except HandsError:
                members = ()
            for pid in members:
                self._track(pid)
            if table is not None:
                children: dict[int, list[int]] = {}
                for pid, ppid in table:
                    if pid != ppid:
                        children.setdefault(ppid, []).append(pid)
                pending = list(self._tracked)
                while pending:
                    parent = pending.pop()
                    for child in children.get(parent, ()):
                        if child not in self._tracked and self._track(child, via=parent):
                            pending.append(child)
            self._prune()

    def pids(self) -> tuple[int, ...]:
        """Pids vivos del árbol: los del Job y los escapados rastreados."""
        with self._lock:
            alive = {pid for pid, tracked in self._tracked.items() if not wait_process(tracked.handle, 0)}
        try:
            members = set(self._job.pids()) if not self._job.closed else set()
        except HandsError:
            members = set()
        return tuple(sorted(alive | members))

    def escaped_alive(self) -> int:
        """Cuántos procesos rastreados FUERA del Job siguen vivos."""
        with self._lock:
            return sum(1 for tracked in self._tracked.values()
                       if not tracked.in_job and not wait_process(tracked.handle, 0))

    def kill(self, exit_code: int = 1) -> list[int]:
        """Termina el Job y cada descendiente rastreado, en rondas (un escapado
        puede haber creado otro mientras). Devuelve HANDLEs (SYNCHRONIZE) de
        todo lo terminado para esperar su salida; quien llama los cierra."""
        waits: list[int] = []
        self.refresh()
        if not self._job.closed:
            with contextlib.suppress(HandsError):
                waits += self._job.member_handles()
            with contextlib.suppress(HandsError):
                self._job.terminate(exit_code)
        done: set[int] = set()
        for _ in range(KILL_ROUNDS):
            killed = 0
            with self._lock:
                for pid, tracked in list(self._tracked.items()):
                    if pid in done or wait_process(tracked.handle, 0):
                        continue
                    terminate_process(tracked.handle, exit_code)
                    done.add(pid)
                    killed += 1
                    with contextlib.suppress(HandsError):
                        waits.append(open_process(pid, SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION))
            self.refresh()
            if not killed:
                break
        return waits

    def close(self) -> None:
        """Termina (último recurso, como kill-on-close) los escapados que
        sigan vivos y suelta los HANDLEs. Idempotente."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            tracked, self._tracked = self._tracked, {}
        self._stop.set()
        port = self._port
        if port is not None:
            with contextlib.suppress(Exception):
                _api().k.PostQueuedCompletionStatus(port, 0, 0, None)  # despierta al hilo; él lo cierra
        for item in tracked.values():
            with contextlib.suppress(Exception):
                if not item.in_job and not wait_process(item.handle, 0):
                    terminate_process(item.handle, 1)
            close_handle(item.handle)

    def __del__(self) -> None:  # red de seguridad, como kill-on-close
        try:
            self.close()
        except Exception:  # noqa: BLE001
            pass

    def __repr__(self) -> str:
        return f"ProcessTree(closed={self._closed}, tracked={len(self._tracked)})"


__all__ = [
    "Job", "PROCESS_JOB_ACCESS", "ProcessTree", "available", "close_handle", "creation_time", "exit_code",
    "open_process", "parent_pid", "pid_alive", "process_table", "resume_process", "terminate_process",
    "wait_handles", "wait_process",
]
