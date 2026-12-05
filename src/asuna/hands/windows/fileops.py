"""Operaciones de archivos con guardas nativas de Windows (ctypes puro).

Este módulo es la mitad nativa de la ruta de archivos de Manos. Todo efecto se
hace sobre rutas largas (`\\\\?\\`) sin normalización del sistema y bajo una
cadena de carpetas sostenida con handles:

- `held_chain` abre cada componente desde la raíz de la unidad hasta el padre
  del objetivo con `FILE_LIST_DIRECTORY`, compartiendo solo lectura y
  escritura (nunca eliminación), así que ninguna carpeta de la cadena puede
  renombrarse ni borrarse mientras dura la operación. Los atributos se leen
  del handle sostenido (no de la ruta): un reparse point (junction, symlink,
  marcador de nube) o algo que no sea carpeta se rechaza.
- Una regresión nativa conocida (ver `actions_local/filesystem.py`):
  `FILE_READ_ATTRIBUTES` por sí solo NO impide renombrar una carpeta; por eso
  la cadena pide `FILE_LIST_DIRECTORY`, que sí participa en el reparto.
- Los objetos se abren con `FILE_FLAG_OPEN_REPARSE_POINT`: nunca se sigue un
  enlace; se inspecciona el enlace mismo y se rechaza.
- La identidad de un objeto es `serie_de_volumen:id_de_archivo` (128 bits con
  `FileIdInfo`); es la misma que devuelve la enumeración de carpetas.
- Reemplazar un archivo no le quita protecciones: conserva sus flujos
  alternos (la marca de la web incluida) y se niega si el archivo nuevo
  tendría otra DACL o si está cifrado con EFS. Mientras se prepara, el
  original no se puede renombrar ni borrar; después se comprueba que el
  objeto reemplazado fue el comprobado.
- La papelera trabaja sin «archivos conectados» (`x.html` no arrastra
  `x_files\\`) y nunca se usa si el objeto podría no caber con holgura.

Ninguna función registra ni devuelve en mensajes rutas, nombres ni contenido:
los errores son `HandsError` con códigos cerrados y detalles numéricos.

El módulo se importa en cualquier plataforma; fuera de Windows cada operación
falla cerrada con `unavailable_platform`.
"""

from __future__ import annotations

import contextlib
import ctypes
import functools
import hashlib
import logging
import os
import re
import struct
import threading
import uuid
from ctypes import POINTER, byref, c_int, c_int64, c_long, c_uint16, c_uint32, c_uint64, c_void_p, c_wchar_p
from dataclasses import dataclass, field
from typing import Callable, Iterator, Literal

from asuna.hands.models import HandsError

logger = logging.getLogger(__name__)

# --- Constantes Win32 -------------------------------------------------------

PREFIX = "\\\\?\\"

GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
DELETE = 0x00010000
SYNCHRONIZE = 0x00100000
FILE_LIST_DIRECTORY = 0x0001
FILE_READ_ATTRIBUTES = 0x0080

FILE_SHARE_READ = 0x1
FILE_SHARE_WRITE = 0x2
FILE_SHARE_DELETE = 0x4
SHARE_RW = FILE_SHARE_READ | FILE_SHARE_WRITE
SHARE_ALL = FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE

CREATE_NEW = 1
OPEN_EXISTING = 3

FILE_ATTRIBUTE_READONLY = 0x1
FILE_ATTRIBUTE_HIDDEN = 0x2
FILE_ATTRIBUTE_SYSTEM = 0x4
FILE_ATTRIBUTE_DIRECTORY = 0x10
FILE_ATTRIBUTE_ARCHIVE = 0x20
FILE_ATTRIBUTE_NORMAL = 0x80
FILE_ATTRIBUTE_REPARSE_POINT = 0x400
FILE_ATTRIBUTE_NOT_CONTENT_INDEXED = 0x2000
FILE_ATTRIBUTE_ENCRYPTED = 0x4000
FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000

MOVEFILE_REPLACE_EXISTING = 0x1
MOVEFILE_WRITE_THROUGH = 0x8
COPY_FILE_FAIL_IF_EXISTS = 0x1
COPY_FILE_COPY_SYMLINK = 0x800
PROGRESS_CONTINUE = 0
PROGRESS_CANCEL = 1

DRIVE_REMOVABLE = 2
DRIVE_FIXED = 3

# Clases (FILE_INFO_BY_HANDLE_CLASS) de Get/SetFileInformationByHandle(Ex).
_CLS_BASIC = 0
_CLS_STANDARD = 1
_CLS_DISPOSITION = 4
_CLS_STREAM = 7
_CLS_ID_BOTH_DIRECTORY = 10
_CLS_ID_BOTH_DIRECTORY_RESTART = 11
_CLS_ID = 18
_CLS_ID_EXTD_DIRECTORY = 19
_CLS_ID_EXTD_DIRECTORY_RESTART = 20
_CLS_RENAME_EX = 22
_FILE_RENAME_FLAG_REPLACE_IF_EXISTS = 0x1
_FILE_RENAME_FLAG_POSIX_SEMANTICS = 0x2

ERROR_FILE_NOT_FOUND = 2
ERROR_PATH_NOT_FOUND = 3
ERROR_ACCESS_DENIED = 5
ERROR_NOT_SAME_DEVICE = 17
ERROR_NO_MORE_FILES = 18
ERROR_WRITE_PROTECT = 19
ERROR_SHARING_VIOLATION = 32
ERROR_NOT_SUPPORTED = 50
ERROR_FILE_EXISTS = 80
ERROR_INVALID_PARAMETER = 87
ERROR_ALREADY_EXISTS = 183
ERROR_MORE_DATA = 234
ERROR_REQUEST_ABORTED = 1235

# Traducción cerrada de errores Win32 a códigos de Manos.
_WIN_CODES: dict[int, str] = {
    ERROR_FILE_NOT_FOUND: "not_found",
    ERROR_PATH_NOT_FOUND: "not_found",
    ERROR_ACCESS_DENIED: "io_error",
    ERROR_NOT_SAME_DEVICE: "unsupported",
    ERROR_WRITE_PROTECT: "read_only",
    ERROR_SHARING_VIOLATION: "io_error",
    33: "io_error",  # ERROR_LOCK_VIOLATION
    ERROR_NOT_SUPPORTED: "unsupported",
    ERROR_FILE_EXISTS: "collision",
    ERROR_INVALID_PARAMETER: "invalid_args",
    112: "io_error",  # ERROR_DISK_FULL
    123: "invalid_args",  # ERROR_INVALID_NAME
    145: "collision",  # ERROR_DIR_NOT_EMPTY
    161: "invalid_args",  # ERROR_BAD_PATHNAME
    ERROR_ALREADY_EXISTS: "collision",
    206: "invalid_args",  # ERROR_FILENAME_EXCED_RANGE
    267: "out_of_scope",  # ERROR_DIRECTORY
    ERROR_REQUEST_ABORTED: "stopped",
    1920: "out_of_scope",  # ERROR_CANT_ACCESS_FILE (reparse no resoluble)
    4390: "out_of_scope",  # ERROR_NOT_A_REPARSE_POINT
}

# Papelera: Windows puede borrar para siempre lo que no cabe; por encima de
# este tamaño se pide una decisión del usuario en vez de arriesgarse.
RECYCLE_MAX_BYTES = 256 * 1024 * 1024
RECYCLE_MAX_ENTRIES = 50_000
# SHFileOperationW no admite `\\?\` ni rutas largas.
SHELL_MAX_PATH = 259
# Capacidad de la papelera cuando el registro no fija `MaxCapacity`: Windows
# usa un porcentaje del volumen (10 % de los primeros 40 GB y 5 % del resto,
# o 10 % plano en versiones viejas); el 5 % del total nunca lo supera.
DEFAULT_BIN_PERCENT = 5
# Holgura: la estimación de lo que ocupa en la papelera cuenta un clúster
# de más por entrada y solo se admite hasta el 90 % de la capacidad.
_CLUSTER_SLACK = 4096
_BIN_USABLE_NUM, _BIN_USABLE_DEN = 9, 10

# Flujos alternos de datos (p. ej. `Zone.Identifier`, la «marca de la web»)
# que el reemplazo copia al archivo nuevo; con más o más grandes, se rechaza.
MAX_STREAMS = 16
MAX_STREAM_BYTES = 1024 * 1024
_STREAM_RE = re.compile(r":[^:\\/\x00-\x1f]{1,255}:\$DATA")
_FILE_NAMED_STREAMS = 0x00040000

# Seguridad (advapi32).
_SE_FILE_OBJECT = 1
_DACL_SECURITY_INFORMATION = 0x4
_SE_DACL_PROTECTED = 0x1000

_CHUNK = 1024 * 1024
_EPOCH_AS_FILETIME = 116_444_736_000_000_000
_DIR_HOLD_ACCESS = FILE_LIST_DIRECTORY | FILE_READ_ATTRIBUTES | SYNCHRONIZE
_PROBE_ACCESS = FILE_READ_ATTRIBUTES | SYNCHRONIZE
_DIR_FLAGS = FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT
_FILE_FLAGS = FILE_ATTRIBUTE_NORMAL | FILE_FLAG_OPEN_REPARSE_POINT
_RECYCLE_DIR = "$recycle.bin"


# --- Estructuras (tipos básicos de ctypes: importables en cualquier SO) ----


class _FILETIME(ctypes.Structure):
    _fields_ = [("lo", c_uint32), ("hi", c_uint32)]


class _BY_HANDLE_FILE_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("dwFileAttributes", c_uint32),
        ("ftCreationTime", _FILETIME),
        ("ftLastAccessTime", _FILETIME),
        ("ftLastWriteTime", _FILETIME),
        ("dwVolumeSerialNumber", c_uint32),
        ("nFileSizeHigh", c_uint32),
        ("nFileSizeLow", c_uint32),
        ("nNumberOfLinks", c_uint32),
        ("nFileIndexHigh", c_uint32),
        ("nFileIndexLow", c_uint32),
    ]


class _FILE_ID_INFO(ctypes.Structure):
    _fields_ = [("VolumeSerialNumber", c_uint64), ("FileId", ctypes.c_ubyte * 16)]


class _FILE_BASIC_INFO(ctypes.Structure):
    _fields_ = [
        ("CreationTime", c_int64),
        ("LastAccessTime", c_int64),
        ("LastWriteTime", c_int64),
        ("ChangeTime", c_int64),
        ("FileAttributes", c_uint32),
    ]


class _SHQUERYRBINFO(ctypes.Structure):
    # shellapi.h empaqueta a 1 byte solo en 32 bits; en x64 es alineación natural.
    if ctypes.sizeof(c_void_p) == 4:
        _pack_ = 1
    _fields_ = [("cbSize", c_uint32), ("i64Size", c_int64), ("i64NumItems", c_int64)]


class _SHFILEOPSTRUCTW(ctypes.Structure):
    if ctypes.sizeof(c_void_p) == 4:
        _pack_ = 1
    _fields_ = [
        ("hwnd", c_void_p),
        ("wFunc", c_uint32),
        ("pFrom", c_void_p),
        ("pTo", c_void_p),
        ("fFlags", c_uint16),
        ("fAnyOperationsAborted", c_int),
        ("hNameMappings", c_void_p),
        ("lpszProgressTitle", c_wchar_p),
    ]


_FO_DELETE = 3
_FOF_SILENT = 0x4
_FOF_NOCONFIRMATION = 0x10
_FOF_ALLOWUNDO = 0x40
_FOF_NOCONFIRMMKDIR = 0x200
_FOF_NOERRORUI = 0x400
# Sin esto, el shell aplica la «conexión de archivos»: al borrar `x.html`
# arrastra también `x_files\` (y viceversa), que nadie pidió ni se midió.
_FOF_NO_CONNECTED_ELEMENTS = 0x2000
# Última defensa si la estimación de capacidad fallara: en vez de destruir
# en silencio, el shell pregunta al usuario antes de un borrado definitivo (el
# diálogo es del propio proceso de Shoko, que Manos nunca toca).
_FOF_WANTNUKEWARNING = 0x4000
RECYCLE_FLAGS = (_FOF_ALLOWUNDO | _FOF_NOCONFIRMATION | _FOF_SILENT | _FOF_NOERRORUI | _FOF_NOCONFIRMMKDIR
                 | _FOF_NO_CONNECTED_ELEMENTS | _FOF_WANTNUKEWARNING)


# --- Carga perezosa de las DLL -------------------------------------------------


def _require_windows() -> None:
    if os.name != "nt":
        raise HandsError("unavailable_platform", "operaciones de archivos nativas solo en Windows")


@functools.lru_cache(maxsize=1)
def _load_kernel32():
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    progress = ctypes.WINFUNCTYPE(c_uint32, c_int64, c_int64, c_int64, c_int64, c_uint32, c_uint32,
                                  c_void_p, c_void_p, c_void_p)
    signatures = {
        "CreateFileW": (c_void_p, (c_wchar_p, c_uint32, c_uint32, c_void_p, c_uint32, c_uint32, c_void_p)),
        "CloseHandle": (c_int, (c_void_p,)),
        "GetFileInformationByHandle": (c_int, (c_void_p, POINTER(_BY_HANDLE_FILE_INFORMATION))),
        "GetFileInformationByHandleEx": (c_int, (c_void_p, c_int, c_void_p, c_uint32)),
        "SetFileInformationByHandle": (c_int, (c_void_p, c_int, c_void_p, c_uint32)),
        "GetFinalPathNameByHandleW": (c_uint32, (c_void_p, c_wchar_p, c_uint32, c_uint32)),
        "GetDriveTypeW": (c_uint32, (c_wchar_p,)),
        "CreateDirectoryW": (c_int, (c_wchar_p, c_void_p)),
        "MoveFileExW": (c_int, (c_wchar_p, c_wchar_p, c_uint32)),
        "CopyFileExW": (c_int, (c_wchar_p, c_wchar_p, progress, c_void_p, POINTER(c_int), c_uint32)),
        "ReadFile": (c_int, (c_void_p, c_void_p, c_uint32, POINTER(c_uint32), c_void_p)),
        "WriteFile": (c_int, (c_void_p, c_void_p, c_uint32, POINTER(c_uint32), c_void_p)),
        "SetFilePointerEx": (c_int, (c_void_p, c_int64, POINTER(c_int64), c_uint32)),
        "FlushFileBuffers": (c_int, (c_void_p,)),
        "GetVolumeNameForVolumeMountPointW": (c_int, (c_wchar_p, c_wchar_p, c_uint32)),
        "FindFirstFileNameW": (c_void_p, (c_wchar_p, c_uint32, POINTER(c_uint32), c_wchar_p)),
        "FindNextFileNameW": (c_int, (c_void_p, POINTER(c_uint32), c_wchar_p)),
        "FindClose": (c_int, (c_void_p,)),
        "LocalFree": (c_void_p, (c_void_p,)),
        "GetDiskFreeSpaceExW": (c_int, (c_wchar_p, POINTER(c_uint64), POINTER(c_uint64), POINTER(c_uint64))),
        "GetVolumeInformationByHandleW": (c_int, (c_void_p, c_wchar_p, c_uint32, POINTER(c_uint32),
                                                  POINTER(c_uint32), POINTER(c_uint32), c_wchar_p, c_uint32)),
    }
    for name, (restype, argtypes) in signatures.items():
        fn = getattr(k, name)
        fn.restype = restype
        fn.argtypes = argtypes
    return k, progress


def _k32():
    _require_windows()
    return _load_kernel32()[0]


@functools.lru_cache(maxsize=1)
def _load_shell():
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    shell32.SHFileOperationW.argtypes = (POINTER(_SHFILEOPSTRUCTW),)
    shell32.SHFileOperationW.restype = c_int
    shell32.SHQueryRecycleBinW.argtypes = (c_wchar_p, POINTER(_SHQUERYRBINFO))
    shell32.SHQueryRecycleBinW.restype = c_long
    ole32 = ctypes.WinDLL("ole32", use_last_error=True)
    ole32.CoInitializeEx.argtypes = (c_void_p, c_uint32)
    ole32.CoInitializeEx.restype = c_long
    ole32.CoUninitialize.argtypes = ()
    ole32.CoUninitialize.restype = None
    return shell32, ole32


@functools.lru_cache(maxsize=1)
def _load_advapi():
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    advapi.GetSecurityInfo.argtypes = (c_void_p, c_int, c_uint32, POINTER(c_void_p), POINTER(c_void_p),
                                       POINTER(c_void_p), POINTER(c_void_p), POINTER(c_void_p))
    advapi.GetSecurityInfo.restype = c_uint32
    advapi.GetSecurityDescriptorControl.argtypes = (c_void_p, POINTER(c_uint16), POINTER(c_uint32))
    advapi.GetSecurityDescriptorControl.restype = c_int
    return advapi


_INVALID_HANDLE = c_void_p(-1).value


# --- Errores -------------------------------------------------------------------


def _fail(label: str, err: int, *, attempted: bool = False, **extra) -> HandsError:
    code = _WIN_CODES.get(err, "io_error")
    detail = {"winerror": int(err), **extra}
    logger.debug("fileops.%s falló con código %s", label, code)
    return HandsError(code, f"{label}: error nativo {err}", attempted=attempted, detail=detail)


def _last_error() -> int:
    return ctypes.get_last_error()


# --- Detención cooperativa -------------------------------------------------------


class StopToken:
    """Interruptor de UNA operación: combina la parada global del adaptador
    con la cancelación propia de la llamada. Las operaciones lo consultan
    justo antes de cada efecto y dentro de los bucles largos."""

    def __init__(self, *events: threading.Event) -> None:
        self._events = events
        self._own = threading.Event()

    def cancel(self) -> None:
        self._own.set()

    @property
    def stopped(self) -> bool:
        return self._own.is_set() or any(event.is_set() for event in self._events)

    def check(self, *, attempted: bool = False) -> None:
        if self.stopped:
            raise HandsError("stopped", "operación detenida", attempted=attempted)


_NEVER = StopToken()


# --- Rutas (comprobación estructural defensiva) ---------------------------------

# La validación completa vive en `asuna.hands.files`; aquí solo se vuelve a
# exigir la forma canónica para que una llamada directa no pueda colar una
# ruta relativa, UNC, de dispositivo o con componentes especiales.
_COMPONENT_RE = re.compile(r'[^\\/:*?"<>|\x00-\x1f]{1,255}')
_ROOT_RE = re.compile(r"([A-Za-z]:)((?:\\[^\\]+)+)")


def _check_component(part: str) -> str:
    if (not isinstance(part, str) or not _COMPONENT_RE.fullmatch(part) or part in (".", "..")
            or part.endswith((".", " "))):
        raise HandsError("invalid_args", "componente de ruta no canónico")
    return part


def split_root(root: str) -> tuple[str, tuple[str, ...]]:
    """`C:\\a\\b` → (`C:`, (`a`, `b`)). Exige una ruta canónica de unidad."""
    if not isinstance(root, str):
        raise HandsError("invalid_args", "raíz no canónica")
    match = _ROOT_RE.fullmatch(root)
    if not match:
        raise HandsError("out_of_scope", "raíz no canónica", detail={"reason": "root_form"})
    parts = tuple(_check_component(part) for part in match.group(2).split("\\")[1:])
    return match.group(1).upper(), parts


def join_long(drive: str, parts: tuple[str, ...]) -> str:
    base = PREFIX + drive + "\\"
    return base + "\\".join(parts)


def _leaf(path: str) -> str:
    return path.rsplit("\\", 1)[-1]


def _parent(path: str) -> str:
    return path.rsplit("\\", 1)[0]


def shell_path(path: str) -> str:
    """Ruta sin el prefijo `\\\\?\\` (para APIs del shell)."""
    return path[len(PREFIX):] if path.startswith(PREFIX) else path


# --- Handles e información -------------------------------------------------------


def _open(path: str, access: int, share: int, disposition: int, flags: int, *, label: str = "open") -> int:
    k = _k32()
    handle = k.CreateFileW(path, access, share, None, disposition, flags, None)
    if handle is None or handle == _INVALID_HANDLE:
        raise _fail(label, _last_error())
    return handle


def _close(handle: int | None) -> None:
    if handle:
        _k32().CloseHandle(handle)


@dataclass(frozen=True, repr=False)
class FileInfo:
    """Metadatos leídos de un handle (nunca de la ruta)."""

    attributes: int
    size: int
    mtime: float
    nlink: int
    identity: str

    @property
    def is_dir(self) -> bool:
        return bool(self.attributes & FILE_ATTRIBUTE_DIRECTORY)

    @property
    def is_reparse(self) -> bool:
        return bool(self.attributes & FILE_ATTRIBUTE_REPARSE_POINT)

    @property
    def readonly(self) -> bool:
        return bool(self.attributes & FILE_ATTRIBUTE_READONLY)

    def __repr__(self) -> str:
        return f"FileInfo(is_dir={self.is_dir}, reparse={self.is_reparse}, nlink={self.nlink})"


def _filetime(value: int) -> float:
    return (value - _EPOCH_AS_FILETIME) / 10_000_000 if value else 0.0


def format_identity(serial: int, file_id: int) -> str:
    return f"{serial:016x}:{file_id:032x}"


def _file_id(handle: int) -> tuple[int, int]:
    """(serie de volumen, id de archivo) con `FileIdInfo` (128 bits); si el
    sistema de archivos no lo admite, cae a `GetFileInformationByHandle`."""
    k = _k32()
    info = _FILE_ID_INFO()
    if k.GetFileInformationByHandleEx(handle, _CLS_ID, byref(info), ctypes.sizeof(info)):
        return int(info.VolumeSerialNumber), int.from_bytes(bytes(info.FileId), "little")
    legacy = _BY_HANDLE_FILE_INFORMATION()
    if not k.GetFileInformationByHandle(handle, byref(legacy)):
        raise _fail("identity", _last_error())
    return int(legacy.dwVolumeSerialNumber), (legacy.nFileIndexHigh << 32) | legacy.nFileIndexLow


def identity(handle: int) -> str:
    """Identidad estable `serie:id` del objeto abierto por `handle`."""
    return format_identity(*_file_id(handle))


def file_info(handle: int) -> FileInfo:
    k = _k32()
    info = _BY_HANDLE_FILE_INFORMATION()
    if not k.GetFileInformationByHandle(handle, byref(info)):
        raise _fail("stat", _last_error())
    write = (info.ftLastWriteTime.hi << 32) | info.ftLastWriteTime.lo
    attributes = int(info.dwFileAttributes)
    size = 0 if attributes & FILE_ATTRIBUTE_DIRECTORY else (info.nFileSizeHigh << 32) | info.nFileSizeLow
    return FileInfo(attributes=attributes, size=size, mtime=_filetime(write),
                    nlink=int(info.nNumberOfLinks), identity=identity(handle))


def actual_name(handle: int) -> str:
    """Nombre real (con sus mayúsculas) del objeto abierto."""
    k = _k32()
    size = 1024
    for _ in range(3):
        buffer = ctypes.create_unicode_buffer(size)
        # FILE_NAME_NORMALIZED (0) | VOLUME_NAME_NONE (4)
        needed = k.GetFinalPathNameByHandleW(handle, buffer, size, 0x4)
        if needed == 0:
            raise _fail("name", _last_error())
        if needed < size:
            return _leaf(buffer.value)
        size = needed + 1
    raise HandsError("io_error", "nombre final inestable")


def _volume_path(handle: int) -> str:
    """Ruta del objeto relativa a su volumen (solo para comprobar la papelera)."""
    k = _k32()
    buffer = ctypes.create_unicode_buffer(32_768)
    needed = k.GetFinalPathNameByHandleW(handle, buffer, 32_768, 0x4)
    if needed == 0 or needed >= 32_768:
        raise _fail("name", _last_error())
    return buffer.value


def probe(path: str) -> tuple[FileInfo, str]:
    """Abre el objeto SIN seguir enlaces y devuelve (info, nombre real)."""
    handle = _open(path, _PROBE_ACCESS, SHARE_ALL, OPEN_EXISTING, _DIR_FLAGS, label="probe")
    try:
        return file_info(handle), actual_name(handle)
    finally:
        _close(handle)


def stat_path(path: str) -> FileInfo:
    return probe(path)[0]


_ERROR_HANDLE_EOF = 38
_MAX_LINK_NAMES = 64


def link_names(path: str) -> tuple[str, ...]:
    """Todos los nombres (relativos al volumen, «\\carpeta\\archivo») de un
    archivo con enlaces duros. Sirve para negar la lectura de un enlace cuyo
    otro nombre vive en una carpeta protegida."""
    k = _k32()
    size = 32_768
    buffer = ctypes.create_unicode_buffer(size)
    length = c_uint32(size)
    handle = k.FindFirstFileNameW(path, 0, byref(length), buffer)
    if handle is None or handle == _INVALID_HANDLE:
        raise _fail("links", _last_error())
    names = [buffer.value]
    try:
        while True:
            length = c_uint32(size)
            if not k.FindNextFileNameW(handle, byref(length), buffer):
                err = _last_error()
                if err == _ERROR_HANDLE_EOF:
                    return tuple(names)
                raise _fail("links", err)
            names.append(buffer.value)
            if len(names) > _MAX_LINK_NAMES:
                raise HandsError("unsupported", "demasiados enlaces duros", detail={"reason": "too_many_links"})
    finally:
        k.FindClose(handle)


def reject_link(info: FileInfo, *, allow_hardlink: bool = False) -> None:
    """Rechaza reparse points y, salvo que se permita, enlaces duros."""
    if info.is_reparse:
        raise HandsError("out_of_scope", "el objetivo es un enlace o reparse point", detail={"reason": "reparse"})
    if not allow_hardlink and not info.is_dir and info.nlink != 1:
        raise HandsError("out_of_scope", "el objetivo tiene enlaces duros", detail={"reason": "hardlink"})


# --- Cadena sostenida ---------------------------------------------------------------


@dataclass(repr=False)
class Chain:
    """Cadena de carpetas sostenidas durante UNA operación."""

    drive: str
    drive_type: int
    target: str  # ruta larga del objetivo (sin abrir, salvo include_target)
    parent: str  # ruta larga del padre del objetivo (sostenido)
    parent_handle: int
    target_handle: int | None
    identities: tuple[str, ...]
    _handles: list[int] = field(default_factory=list)

    def __repr__(self) -> str:
        return f"Chain(depth={len(self.identities)}, target_held={self.target_handle is not None})"


def _hold_dir(path: str, deny: frozenset[str]) -> tuple[int, FileInfo]:
    handle = _open(path, _DIR_HOLD_ACCESS, SHARE_RW, OPEN_EXISTING, _DIR_FLAGS, label="hold")
    try:
        info = file_info(handle)
        if info.is_reparse:
            raise HandsError("out_of_scope", "un componente es un enlace o reparse point", detail={"reason": "reparse"})
        if not info.is_dir:
            raise HandsError("out_of_scope", "un componente no es una carpeta", detail={"reason": "not_directory"})
        if info.identity in deny:
            raise HandsError("policy_denied", "carpeta protegida de Shoko", detail={"reason": "protected"})
    except BaseException:
        _close(handle)
        raise
    return handle, info


@contextlib.contextmanager
def held_chain(root: str, rel_parts: tuple[str, ...] = (), *, include_target: bool = False,
               deny: frozenset[str] = frozenset()) -> Iterator[Chain]:
    """Sostiene la cadena desde la unidad hasta el padre del objetivo.

    `root` es una ruta canónica `X:\\a\\b` (validada por `files.validate_root`)
    en una unidad local fija o extraíble, nunca la raíz de la unidad.
    `rel_parts` son componentes ya validados. Con `include_target` también se
    sostiene el objetivo, que debe ser una carpeta. `deny` son identidades de
    carpetas protegidas: si alguna aparece en la cadena, `policy_denied`.
    """
    k = _k32()
    drive, root_parts = split_root(root)
    if not root_parts:
        raise HandsError("out_of_scope", "la raíz de una unidad no es un espacio válido", detail={"reason": "drive_root"})
    parts = root_parts + tuple(_check_component(part) for part in rel_parts)
    drive_type = int(k.GetDriveTypeW(drive + "\\"))
    if drive_type not in (DRIVE_REMOVABLE, DRIVE_FIXED):
        raise HandsError("out_of_scope", "unidad no local", detail={"reason": "drive_type", "drive_type": drive_type})
    anchor = PREFIX + drive + "\\"
    paths = [anchor] + [join_long(drive, parts[:i]) for i in range(1, len(parts) + 1)]
    held = paths if include_target else paths[:-1]
    handles: list[int] = []
    identities: list[str] = []
    try:
        # De la unidad hacia abajo: un componente posterior ya no puede
        # sustituir a uno anterior, que sigue sostenido sin compartir DELETE.
        for path in held:
            handle, info = _hold_dir(path, deny)
            handles.append(handle)
            identities.append(info.identity)
        target_handle = handles[-1] if include_target else None
        parent_handle = handles[-2] if include_target else handles[-1]
        yield Chain(drive=drive, drive_type=drive_type, target=paths[-1], parent=paths[-2],
                    parent_handle=parent_handle, target_handle=target_handle,
                    identities=tuple(identities), _handles=handles)
    finally:
        for handle in reversed(handles):
            _close(handle)


# --- Enumeración por handle ------------------------------------------------------------


@dataclass(frozen=True, repr=False)
class DirEntryInfo:
    name: str
    attributes: int
    size: int
    mtime: float
    identity: str
    reparse_tag: int = 0

    @property
    def is_dir(self) -> bool:
        return bool(self.attributes & FILE_ATTRIBUTE_DIRECTORY)

    @property
    def is_reparse(self) -> bool:
        return bool(self.attributes & FILE_ATTRIBUTE_REPARSE_POINT)

    def __repr__(self) -> str:
        return f"DirEntryInfo(is_dir={self.is_dir}, reparse={self.is_reparse})"


# Si el sistema de archivos no admite la clase extendida (128 bits), se usa
# FileIdBothDirectoryInfo con el id de 64 bits extendido con ceros, que es
# exactamente lo que `FileIdInfo` devuelve en NTFS.
_EXTD_UNSUPPORTED = {"value": False}


def _parse_extd(raw: bytes, serial: int) -> Iterator[DirEntryInfo]:
    offset = 0
    while True:
        nxt, _, _, _, lwt, _, eof, _, attrs, name_len, _, tag = struct.unpack_from("<IIqqqqqqIIII", raw, offset)
        file_id = int.from_bytes(raw[offset + 72:offset + 88], "little")
        name = raw[offset + 88:offset + 88 + name_len].decode("utf-16-le", "surrogatepass")
        yield DirEntryInfo(name, attrs, 0 if attrs & FILE_ATTRIBUTE_DIRECTORY else eof, _filetime(lwt),
                           format_identity(serial, file_id), tag if attrs & FILE_ATTRIBUTE_REPARSE_POINT else 0)
        if not nxt:
            return
        offset += nxt


def _parse_both(raw: bytes, serial: int) -> Iterator[DirEntryInfo]:
    offset = 0
    while True:
        nxt, _, _, _, lwt, _, eof, _, attrs, name_len, ea = struct.unpack_from("<IIqqqqqqIII", raw, offset)
        (file_id,) = struct.unpack_from("<Q", raw, offset + 96)
        name = raw[offset + 104:offset + 104 + name_len].decode("utf-16-le", "surrogatepass")
        yield DirEntryInfo(name, attrs, 0 if attrs & FILE_ATTRIBUTE_DIRECTORY else eof, _filetime(lwt),
                           format_identity(serial, file_id), ea if attrs & FILE_ATTRIBUTE_REPARSE_POINT else 0)
        if not nxt:
            return
        offset += nxt


def list_handle(handle: int, *, max_scan: int = 100_000,
                token: StopToken = _NEVER) -> tuple[list[DirEntryInfo], bool]:
    """Enumera la carpeta abierta por `handle` (sin volver a resolver la ruta).
    Devuelve (entradas sin «.» ni «..», truncado)."""
    k = _k32()
    serial, _ = _file_id(handle)
    buffer = ctypes.create_string_buffer(64 * 1024)
    extd = not _EXTD_UNSUPPORTED["value"]
    info_class = _CLS_ID_EXTD_DIRECTORY_RESTART if extd else _CLS_ID_BOTH_DIRECTORY_RESTART
    entries: list[DirEntryInfo] = []
    while True:
        token.check()
        if not k.GetFileInformationByHandleEx(handle, info_class, buffer, len(buffer)):
            err = _last_error()
            if err == ERROR_NO_MORE_FILES:
                return entries, False
            if extd and err in (ERROR_INVALID_PARAMETER, ERROR_NOT_SUPPORTED) and not entries:
                _EXTD_UNSUPPORTED["value"] = True
                extd = False
                info_class = _CLS_ID_BOTH_DIRECTORY_RESTART
                continue
            raise _fail("list", err)
        parser = _parse_extd if extd else _parse_both
        for entry in parser(buffer.raw, serial):
            if entry.name in (".", ".."):
                continue
            entries.append(entry)
            if len(entries) >= max_scan:
                return entries, True
        info_class = _CLS_ID_EXTD_DIRECTORY if extd else _CLS_ID_BOTH_DIRECTORY


def _sort_key(entry: DirEntryInfo) -> tuple[str, str]:
    return entry.name.casefold(), entry.name


def walk(root_path: str, root_handle: int, *, token: StopToken = _NEVER,
         skip_dir: Callable[[str], bool] | None = None, deny: frozenset[str] = frozenset(),
         max_depth: int = 64, max_scan_per_dir: int = 100_000, stats: dict[str, bool] | None = None,
         ) -> Iterator[tuple[tuple[str, ...], DirEntryInfo]]:
    """Recorrido en profundidad (orden por nombre) que NUNCA sigue enlaces.

    Cada carpeta en curso queda sostenida sin compartir DELETE mientras se
    visitan sus hijas, así que ningún antecesor puede cambiarse por un
    junction a mitad del recorrido. Las carpetas reparse, protegidas o las
    que `skip_dir` descarta se reportan pero no se recorren. Una carpeta que
    no se puede abrir, que ya no coincide con la identidad enumerada, que
    supera `max_depth` o `max_scan_per_dir` deja `stats["incomplete"] = True`.
    """
    report = stats if stats is not None else {}

    def _listed(handle: int) -> Iterator[DirEntryInfo]:
        items, truncated = list_handle(handle, max_scan=max_scan_per_dir, token=token)
        if truncated:
            report["incomplete"] = True
        return iter(sorted(items, key=_sort_key))

    stack: list[tuple[tuple[str, ...], str, Iterator[DirEntryInfo], int | None]] = [
        ((), root_path, _listed(root_handle), None)]
    try:
        while stack:
            token.check()
            rel, path, iterator, _handle = stack[-1]
            entry = next(iterator, None)
            if entry is None:
                _, _, _, handle = stack.pop()
                _close(handle)
                continue
            child_rel = rel + (entry.name,)
            yield child_rel, entry
            if (not entry.is_dir or entry.is_reparse or entry.identity in deny
                    or (skip_dir is not None and skip_dir(entry.name))):
                continue
            if len(stack) >= max_depth:
                report["incomplete"] = True
                continue
            child = path + "\\" + entry.name
            try:
                handle, info = _hold_dir(child, deny)
            except HandsError:
                report["incomplete"] = True
                continue
            if info.identity != entry.identity:
                _close(handle)
                report["incomplete"] = True
                continue
            try:
                children = _listed(handle)
            except HandsError as exc:
                _close(handle)
                if exc.code == "stopped":
                    raise
                report["incomplete"] = True
                continue
            stack.append((child_rel, child, children, handle))
    finally:
        for _, _, _, handle in stack:
            _close(handle)


# --- Lectura y escritura por handle ------------------------------------------------


def _read_into(handle: int, buffer, size: int) -> int:
    k = _k32()
    read = c_uint32(0)
    if not k.ReadFile(handle, buffer, size, byref(read), None):
        raise _fail("read", _last_error())
    return int(read.value)


def _write_all(handle: int, data: bytes, *, attempted: bool) -> None:
    k = _k32()
    offset = 0
    while offset < len(data):
        chunk = data[offset:offset + _CHUNK]
        raw = (ctypes.c_char * len(chunk)).from_buffer_copy(chunk)
        written = c_uint32(0)
        if not k.WriteFile(handle, raw, len(chunk), byref(written), None):
            raise _fail("write", _last_error(), attempted=attempted)
        if written.value == 0:
            raise HandsError("io_error", "escritura sin avance", attempted=attempted)
        offset += int(written.value)


def _seek(handle: int, position: int) -> None:
    if not _k32().SetFilePointerEx(handle, position, None, 0):
        raise _fail("seek", _last_error())


def _flush(handle: int, *, attempted: bool) -> None:
    if not _k32().FlushFileBuffers(handle):
        raise _fail("flush", _last_error(), attempted=attempted)


@dataclass(frozen=True, repr=False)
class ReadResult:
    head: bytes  # los primeros `max_bytes` bytes
    sha256: str  # huella del contenido COMPLETO
    size: int
    truncated: bool
    info: FileInfo

    def __repr__(self) -> str:
        return f"ReadResult(size={self.size}, truncated={self.truncated})"


def _hash_handle(handle: int, *, keep: int, token: StopToken) -> tuple[bytes, str, int]:
    digest = hashlib.sha256()
    kept = bytearray()
    buffer = ctypes.create_string_buffer(_CHUNK)
    total = 0
    while True:
        token.check()
        count = _read_into(handle, buffer, _CHUNK)
        if count == 0:
            break
        chunk = ctypes.string_at(buffer, count)
        digest.update(chunk)
        if len(kept) < keep:
            kept += chunk[:keep - len(kept)]
        total += count
    return bytes(kept), digest.hexdigest(), total


def _reject_protected(info: FileInfo, forbid: frozenset[str]) -> None:
    if info.identity in forbid:
        raise HandsError("policy_denied", "dato protegido de Shoko", detail={"reason": "protected"})


def read_file(path: str, *, max_bytes: int, token: StopToken = _NEVER, share: int = SHARE_RW,
              expect_identity: str | None = None, forbid: frozenset[str] = frozenset()) -> ReadResult:
    """Lee un archivo regular sin seguir enlaces: guarda los primeros
    `max_bytes` y calcula el SHA-256 de todo el contenido. Los enlaces duros
    se admiten para lectura; los reparse points no. `forbid` son identidades
    protegidas (p. ej. la clave maestra alcanzada por otro nombre)."""
    info = stat_path(path)
    if info.is_dir:
        raise HandsError("unsupported", "el objetivo es una carpeta", detail={"reason": "directory"})
    reject_link(info, allow_hardlink=True)
    _reject_protected(info, forbid)
    handle = _open(path, GENERIC_READ | FILE_READ_ATTRIBUTES | SYNCHRONIZE, share, OPEN_EXISTING,
                   _FILE_FLAGS, label="read")
    try:
        opened = file_info(handle)
        if opened.identity != info.identity or opened.is_reparse or opened.is_dir:
            raise HandsError("target_changed", "el archivo cambió al abrirlo")
        if expect_identity is not None and opened.identity != expect_identity:
            raise HandsError("target_changed", "el archivo no es el esperado")
        head, digest, size = _hash_handle(handle, keep=max_bytes, token=token)
        return ReadResult(head=head, sha256=digest, size=size, truncated=size > max_bytes, info=opened)
    finally:
        _close(handle)


def _mark_delete(handle: int) -> bool:
    """Marca para borrar el objeto abierto (solo archivos creados por nosotros)."""
    flag = ctypes.c_ubyte(1)
    return bool(_k32().SetFileInformationByHandle(handle, _CLS_DISPOSITION, byref(flag), 1))


def _exists(path: str) -> bool | None:
    """True/False si se sabe; None si no se pudo determinar."""
    try:
        stat_path(path)
        return True
    except HandsError as exc:
        return False if exc.code == "not_found" else None


@dataclass(frozen=True, repr=False)
class WriteResult:
    sha256: str
    size: int
    identity: str
    previous_sha256: str | None = None

    def __repr__(self) -> str:
        return f"WriteResult(size={self.size})"


def _write_and_verify(handle: int, data: bytes, *, attempted: bool) -> None:
    _write_all(handle, data, attempted=attempted)
    _flush(handle, attempted=attempted)
    _seek(handle, 0)
    buffer = ctypes.create_string_buffer(len(data) + 1)
    got = bytearray()
    while len(got) < len(data) + 1:
        count = _read_into(handle, buffer, len(data) + 1 - len(got))
        if count == 0:
            break
        got += ctypes.string_at(buffer, count)
    if bytes(got) != data:
        raise HandsError("verification_failed", "la relectura no coincide", attempted=attempted)


def create_exclusive(path: str, data: bytes, *, token: StopToken = _NEVER) -> WriteResult:
    """Crea el archivo con `CREATE_NEW` (nunca sigue ni sobrescribe nada),
    escribe, sincroniza y relee. Si algo falla después de crearlo, se borra
    el archivo propio por su handle y se informa si quedó rastro."""
    token.check()
    try:
        handle = _open(path, GENERIC_READ | GENERIC_WRITE | DELETE | FILE_READ_ATTRIBUTES | SYNCHRONIZE, 0,
                       CREATE_NEW, _FILE_FLAGS, label="create")
    except HandsError as exc:
        # Una carpeta con ese nombre da ACCESS_DENIED, no FILE_EXISTS.
        if exc.detail.get("winerror") == ERROR_ACCESS_DENIED and _exists(path):
            raise HandsError("collision", "ya existe algo con ese nombre", detail=exc.detail) from None
        raise
    try:
        info = file_info(handle)
        try:
            if info.is_reparse or info.is_dir or info.nlink != 1:
                raise HandsError("verification_failed", "el archivo creado no es regular", attempted=True)
            # La creación es el punto de compromiso: la escritura pequeña y
            # acotada termina y se comprueba aunque llegue una detención ahora.
            _write_and_verify(handle, data, attempted=True)
        except HandsError as exc:
            cleaned = _mark_delete(handle)
            raise HandsError(exc.code, "no se pudo completar la creación", attempted=not cleaned,
                             detail={**exc.detail, "cleaned": cleaned}) from None
        return WriteResult(sha256=hashlib.sha256(data).hexdigest(), size=len(data), identity=info.identity)
    finally:
        _close(handle)


def _rename_by_handle(handle: int, target: str, *, replace: bool) -> int:
    """Renombra el objeto abierto con semántica POSIX (reemplaza aunque el
    destino esté abierto con FILE_SHARE_DELETE). Devuelve 0 o el error."""
    # FILE_RENAME_INFO: {DWORD Flags; HANDLE RootDirectory; DWORD FileNameLength;
    # WCHAR FileName[]}. RootDirectory va alineado al tamaño de puntero.
    name = target.encode("utf-16-le")
    pointer = ctypes.sizeof(c_void_p)
    length_offset = pointer * 2  # tras Flags (+relleno) y RootDirectory
    name_offset = length_offset + 4
    buffer = ctypes.create_string_buffer(name_offset + len(name) + 2 + pointer)
    flags = _FILE_RENAME_FLAG_POSIX_SEMANTICS | (_FILE_RENAME_FLAG_REPLACE_IF_EXISTS if replace else 0)
    struct.pack_into("<I", buffer, 0, flags)
    struct.pack_into("<I", buffer, length_offset, len(name))
    ctypes.memmove(ctypes.addressof(buffer) + name_offset, name, len(name))
    if _k32().SetFileInformationByHandle(handle, _CLS_RENAME_EX, buffer, len(buffer)):
        return 0
    return _last_error()


def _preserve_attributes(handle: int, attributes: int) -> None:
    keep = attributes & (FILE_ATTRIBUTE_HIDDEN | FILE_ATTRIBUTE_SYSTEM | FILE_ATTRIBUTE_NOT_CONTENT_INDEXED)
    if not keep:
        return
    basic = _FILE_BASIC_INFO(0, 0, 0, 0, keep | FILE_ATTRIBUTE_ARCHIVE)
    if not _k32().SetFileInformationByHandle(handle, _CLS_BASIC, byref(basic), ctypes.sizeof(basic)):
        raise _fail("attributes", _last_error())


def unlinked(handle: int) -> bool | None:
    """¿El objeto abierto ya no tiene nombre (reemplazado o borrado)? Tras un
    renombrado POSIX encima de él queda con 0 enlaces y borrado pendiente; si
    alguien lo renombró antes, sigue con su enlace. None = no se sabe."""
    buffer = ctypes.create_string_buffer(24)  # FILE_STANDARD_INFO
    if not _k32().GetFileInformationByHandleEx(handle, _CLS_STANDARD, buffer, len(buffer)):
        return None
    _alloc, _eof, links, delete_pending, _directory = struct.unpack_from("<qqIBB", buffer.raw, 0)
    return links == 0 or bool(delete_pending)


def _refuse_streams(message: str) -> HandsError:
    return HandsError("unsupported", message, detail={"reason": "alternate_streams"})


def _has_named_streams_support(handle: int) -> bool:
    flags = c_uint32(0)
    if not _k32().GetVolumeInformationByHandleW(handle, None, 0, None, None, byref(flags), None, 0):
        return True  # sin saberlo, se supone que sí (falla cerrado arriba)
    return bool(flags.value & _FILE_NAMED_STREAMS)


def stream_names(handle: int) -> tuple[tuple[str, int], ...]:
    """Flujos de datos CON nombre del archivo abierto: (`:nombre:$DATA`,
    tamaño). El flujo principal no se incluye. Un nombre inesperado o una
    lista que no cabe → `unsupported` (nunca se ignora un flujo)."""
    k = _k32()
    buffer = ctypes.create_string_buffer(64 * 1024)
    if not k.GetFileInformationByHandleEx(handle, _CLS_STREAM, buffer, len(buffer)):
        err = _last_error()
        if err == _ERROR_HANDLE_EOF:
            return ()  # ningún flujo
        if err in (ERROR_INVALID_PARAMETER, ERROR_NOT_SUPPORTED) and not _has_named_streams_support(handle):
            return ()  # FAT/exFAT: el sistema de archivos no tiene flujos alternos
        if err == ERROR_MORE_DATA:
            raise _refuse_streams("demasiados flujos alternos")
        raise _fail("streams", err)
    raw = buffer.raw
    names: list[tuple[str, int]] = []
    offset = 0
    while True:
        nxt, name_len, size, _alloc = struct.unpack_from("<IIqq", raw, offset)
        name = raw[offset + 24:offset + 24 + name_len].decode("utf-16-le", "surrogatepass")
        if name != "::$DATA":
            if not _STREAM_RE.fullmatch(name):
                raise _refuse_streams("flujo alterno con nombre no admitido")
            names.append((name, int(size)))
        if not nxt:
            return tuple(names)
        offset += nxt


def _read_bounded(handle: int, limit: int) -> bytes:
    """Lee como máximo `limit + 1` bytes (para detectar que hay más)."""
    buffer = ctypes.create_string_buffer(min(_CHUNK, limit + 1))
    got = bytearray()
    while len(got) <= limit:
        count = _read_into(handle, buffer, min(len(buffer), limit + 1 - len(got)))
        if count == 0:
            break
        got += ctypes.string_at(buffer, count)
    return bytes(got)


def read_streams(path: str, handle: int, *, token: StopToken = _NEVER) -> dict[str, bytes]:
    """Contenido de los flujos con nombre del archivo `path` (abierto y
    sostenido por `handle`), acotado por `MAX_STREAMS` y `MAX_STREAM_BYTES`."""
    names = stream_names(handle)
    if len(names) > MAX_STREAMS or any(size > MAX_STREAM_BYTES for _, size in names):
        raise _refuse_streams("flujos alternos demasiado grandes para conservarlos")
    contents: dict[str, bytes] = {}
    for name, _size in names:
        token.check()
        stream = _open(path + name, GENERIC_READ | SYNCHRONIZE, FILE_SHARE_READ, OPEN_EXISTING, _FILE_FLAGS,
                       label="stream_open")
        try:
            data = _read_bounded(stream, MAX_STREAM_BYTES)
        finally:
            _close(stream)
        if len(data) > MAX_STREAM_BYTES:
            raise _refuse_streams("flujos alternos demasiado grandes para conservarlos")
        contents[name] = data
    return contents


def _write_streams(path: str, contents: dict[str, bytes]) -> None:
    """Crea (nunca sobrescribe) los flujos en el archivo propio `path`. El
    handle principal del temporal tiene acceso DELETE, y NTFS exige que los
    demás flujos del mismo archivo compartan borrado."""
    for name, data in contents.items():
        stream = _open(path + name, GENERIC_READ | GENERIC_WRITE | SYNCHRONIZE, FILE_SHARE_READ | FILE_SHARE_DELETE,
                       CREATE_NEW, _FILE_FLAGS, label="stream_create")
        try:
            _write_and_verify(stream, data, attempted=False)
        finally:
            _close(stream)


def dacl_key(handle: int) -> tuple[bool, tuple[bytes, ...] | None]:
    """(DACL protegida, ACE en orden) del objeto abierto; `None` en lugar de
    la lista = DACL nula. Sirve para comparar permisos efectivos: dos objetos
    con la misma clave conceden exactamente lo mismo."""
    _require_windows()
    advapi = _load_advapi()
    k = _k32()
    dacl = c_void_p()
    descriptor = c_void_p()
    rc = advapi.GetSecurityInfo(handle, _SE_FILE_OBJECT, _DACL_SECURITY_INFORMATION, None, None, byref(dacl),
                                None, byref(descriptor))
    if rc:
        raise _fail("acl", int(rc))
    try:
        control = c_uint16(0)
        revision = c_uint32(0)
        if not advapi.GetSecurityDescriptorControl(descriptor, byref(control), byref(revision)):
            raise _fail("acl", _last_error())
        protected = bool(control.value & _SE_DACL_PROTECTED)
        if not dacl.value:
            return protected, None
        _rev, _sbz1, size, count, _sbz2 = struct.unpack("<BBHHH", ctypes.string_at(dacl.value, 8))
        raw = ctypes.string_at(dacl.value, size)
        aces: list[bytes] = []
        offset = 8
        for _ in range(count):
            if offset + 4 > size:
                raise HandsError("io_error", "ACL mal formada")
            _type, _flags, ace_size = struct.unpack_from("<BBH", raw, offset)
            if ace_size < 4 or offset + ace_size > size:
                raise HandsError("io_error", "ACL mal formada")
            aces.append(raw[offset:offset + ace_size])
            offset += ace_size
        return protected, tuple(aces)
    finally:
        k.LocalFree(descriptor)


def replace_atomic(path: str, data: bytes | Callable[[bytes], bytes], expected_sha256: str, *,
                   token: StopToken = _NEVER, forbid: frozenset[str] = frozenset()) -> WriteResult:
    """Reemplaza un archivo existente solo si su huella actual es la esperada.

    1. Abre el destino sin seguir enlaces compartiendo SOLO lectura: nadie
       puede escribirlo, renombrarlo ni borrarlo mientras se comprueba su
       huella y se prepara el reemplazo (un editor que guarde con «renombrar
       a copia y escribir nuevo» recibe un error en vez de perder su
       versión).
    2. Huella distinta → `collision` con `observed_sha256`. Un archivo
       cifrado con EFS → `unsupported` (el temporal no heredaría el cifrado).
    3. Lee sus flujos alternos con nombre (p. ej. `Zone.Identifier`, la
       marca de la web que usan SmartScreen y PowerShell), acotados.
    4. Escribe un temporal propio con `CREATE_NEW` en la misma carpeta,
       sincroniza y relee; le copia esos flujos y los atributos
       oculto/sistema/no indexado. Si su DACL no es idéntica a la del
       destino (ACE explícitas, herencia desactivada o permisos traídos de
       otra carpeta) → `unsupported` con `reason="acl"`: el reemplazo
       cambiaría quién puede leerlo o escribirlo.
    5. Cambia la guardia por un handle de solo atributos que comparte todo
       (el renombrado POSIX necesita que el destino comparta borrado) y
       renombra el temporal encima por su handle. Si el sistema de archivos
       no admite el renombrado POSIX, comprueba la identidad y usa
       `MoveFileExW(REPLACE_EXISTING | WRITE_THROUGH)`.
    6. Comprueba que el objeto reemplazado fue EL comprobado (quedó sin
       nombre); si alguien lo apartó en la ventana mínima entre soltar la
       guardia y renombrar → `collision` con `attempted=True` y
       `reason="concurrent_change"`.
    7. Relee el destino: misma identidad que el temporal, misma huella y los
       mismos flujos alternos.

    `data` puede ser una función que recibe los primeros bytes actuales (para
    conservar la codificación) y devuelve los bytes nuevos.
    """
    first = stat_path(path)
    if first.is_dir:
        raise HandsError("unsupported", "el objetivo es una carpeta", detail={"reason": "directory"})
    reject_link(first)
    _reject_protected(first, forbid)
    target = _open(path, GENERIC_READ | FILE_READ_ATTRIBUTES | SYNCHRONIZE, FILE_SHARE_READ,
                   OPEN_EXISTING, _FILE_FLAGS, label="replace_open")
    watch = None
    temp_handle = None
    renamed = False
    try:
        info = file_info(target)
        if info.identity != first.identity or info.is_dir:
            raise HandsError("target_changed", "el archivo cambió al abrirlo")
        reject_link(info)
        if info.readonly:
            raise HandsError("read_only", "el archivo es de solo lectura")
        if info.attributes & FILE_ATTRIBUTE_ENCRYPTED:
            raise HandsError("unsupported", "el archivo está cifrado con EFS", detail={"reason": "encrypted"})
        head, observed, _size = _hash_handle(target, keep=4, token=token)
        if observed != expected_sha256:
            raise HandsError("collision", "el archivo cambió desde la última lectura",
                             detail={"observed_sha256": observed})
        streams = read_streams(path, target, token=token)
        target_acl = dacl_key(target)
        payload = data(head) if callable(data) else data
        temp_path = _parent(path) + "\\.shoko-" + uuid.uuid4().hex[:16] + ".tmp"
        temp_handle = _open(temp_path, GENERIC_READ | GENERIC_WRITE | DELETE | FILE_READ_ATTRIBUTES | SYNCHRONIZE,
                            FILE_SHARE_READ | FILE_SHARE_DELETE, CREATE_NEW, _FILE_FLAGS, label="temp")
        try:
            temp_info = file_info(temp_handle)
            if temp_info.is_reparse or temp_info.nlink != 1:
                raise HandsError("verification_failed", "temporal no regular")
            if temp_info.attributes & FILE_ATTRIBUTE_ENCRYPTED:
                raise HandsError("unsupported", "la carpeta cifra lo nuevo y el archivo no lo está",
                                 detail={"reason": "encrypted"})
            if dacl_key(temp_handle) != target_acl:
                raise HandsError("unsupported", "el reemplazo cambiaría los permisos del archivo",
                                 detail={"reason": "acl"})
            _write_and_verify(temp_handle, payload, attempted=False)
            _write_streams(temp_path, streams)
            _preserve_attributes(temp_handle, info.attributes)
            token.check()
            # Cambio de guardia: el handle sin compartir borrado impediría el
            # renombrado; el de atributos sigue al objeto para comprobar
            # después que fue él el reemplazado.
            watch = _open(path, FILE_READ_ATTRIBUTES | SYNCHRONIZE, SHARE_ALL, OPEN_EXISTING, _FILE_FLAGS,
                          label="replace_watch")
            if identity(watch) != info.identity:
                raise HandsError("target_changed", "el archivo cambió antes del reemplazo")
            _close(target)
            target = None
            err = _rename_by_handle(temp_handle, path, replace=True)
            if err in (ERROR_INVALID_PARAMETER, ERROR_NOT_SUPPORTED):
                # Sistema de archivos sin renombrado POSIX: el destino no
                # puede quedar abierto; se comprueba justo antes de mover.
                _close(watch)
                watch = None
                if holds(path, info.identity) is not True:
                    raise HandsError("target_changed", "el archivo cambió antes del reemplazo")
                if not _k32().MoveFileExW(temp_path, path, MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH):
                    err = _last_error()
                else:
                    err = 0
            if err:
                raise _fail("replace", err)
            renamed = True
        except BaseException as exc:
            if not renamed and not _mark_delete(temp_handle) and isinstance(exc, HandsError):
                # El destino sigue intacto, pero queda un «.shoko-*.tmp» propio.
                exc.detail["temp_left"] = True
            raise
        # El temporal ya es el destino: se suelta (su acceso DELETE impediría
        # la relectura) y se comprueba por ruta contra la identidad anotada.
        _close(temp_handle)
        temp_handle = None
        if watch is not None:
            replaced_checked = unlinked(watch)
            _close(watch)
            watch = None
            if replaced_checked is None:
                raise HandsError("verification_failed", "no se pudo saber qué objeto se reemplazó", attempted=True,
                                 detail={"reason": "replaced_unknown"})
            if not replaced_checked:
                # Lo comprobado sigue con nombre en otra parte: lo que había
                # en la ruta en ese instante NO era lo comprobado.
                raise HandsError("collision", "el archivo cambió durante el reemplazo", attempted=True,
                                 detail={"reason": "concurrent_change"})
        new_sha = hashlib.sha256(payload).hexdigest()
        try:
            check = read_file(path, max_bytes=0, share=SHARE_RW)
        except HandsError as exc:
            raise HandsError("verification_failed", "no se pudo releer el reemplazo", attempted=True,
                             detail={"cause": exc.code}) from None
        if check.info.identity != temp_info.identity or check.sha256 != new_sha:
            raise HandsError("verification_failed", "el reemplazo no coincide", attempted=True)
        if streams:
            try:
                kept = _streams_at(path, temp_info.identity)
            except HandsError as exc:
                raise HandsError("verification_failed", "no se pudieron releer los flujos alternos", attempted=True,
                                 detail={"cause": exc.code, "reason": "streams"}) from None
            if kept != streams:
                raise HandsError("verification_failed", "los flujos alternos no coinciden", attempted=True,
                                 detail={"reason": "streams"})
        return WriteResult(sha256=new_sha, size=len(payload), identity=temp_info.identity,
                           previous_sha256=observed)
    finally:
        _close(temp_handle)
        _close(watch)
        _close(target)


def _streams_at(path: str, expect_identity: str) -> dict[str, bytes]:
    handle = _open(path, FILE_READ_ATTRIBUTES | SYNCHRONIZE, SHARE_ALL, OPEN_EXISTING, _FILE_FLAGS,
                   label="streams_check")
    try:
        if identity(handle) != expect_identity:
            raise HandsError("target_changed", "el archivo cambió al releer sus flujos")
        return read_streams(path, handle)
    finally:
        _close(handle)


# --- Mover, copiar, crear carpetas ------------------------------------------------------

MoveState = Literal["done", "not_done", "unknown"]


def holds(path: str, identity_value: str) -> bool | None:
    """¿La ruta EXACTA (con sus mayúsculas) contiene el objeto? None = no se
    sabe. En un volumen sin distinción de mayúsculas, `a.txt` abre también
    `A.txt`; por eso se compara el nombre real y no solo la identidad."""
    try:
        info, name = probe(path)
    except HandsError as exc:
        return False if exc.code == "not_found" else None
    return info.identity == identity_value and name == _leaf(path)


def decide_state(at_src: bool | None, at_dst: bool | None) -> MoveState:
    """`done`: el destino tiene el objeto y el origen ya no; `not_done`: el
    origen lo tiene y el destino no; `unknown`: cualquier otra cosa."""
    if at_dst is None or at_src is None:
        return "unknown"
    if at_dst and not at_src:
        return "done"
    if at_src and not at_dst:
        return "not_done"
    return "unknown"


def move_state(src: str, dst: str, identity_value: str) -> MoveState:
    return decide_state(holds(src, identity_value), holds(dst, identity_value))


def move_no_replace(src: str, dst: str, *, token: StopToken = _NEVER,
                    forbid: frozenset[str] = frozenset()) -> FileInfo:
    """Mueve dentro del mismo volumen sin reemplazar (`MOVEFILE_WRITE_THROUGH`
    sin `REPLACE_EXISTING` ni `COPY_ALLOWED`) y comprueba por identidad."""
    handle = _open(src, _PROBE_ACCESS, SHARE_ALL, OPEN_EXISTING, _DIR_FLAGS, label="move_open")
    try:
        info = file_info(handle)
        reject_link(info)
        if info.identity in forbid:
            raise HandsError("policy_denied", "contiene datos protegidos de Shoko", detail={"reason": "protected"})
        token.check()
        if not _k32().MoveFileExW(src, dst, MOVEFILE_WRITE_THROUGH):
            err = _last_error()
            state = move_state(src, dst, info.identity)
            if state == "not_done":
                raise _fail("move", err)
            if state != "done":
                raise _fail("move", err, attempted=True, state=state, file_id=info.identity)
        state = move_state(src, dst, info.identity)
        if state != "done":
            # El id acompaña al error para que la tarea pueda llamar a
            # `verify_move` más tarde sin adivinar qué objeto se movió.
            raise HandsError("verification_failed", "el movimiento no se pudo comprobar", attempted=True,
                             detail={"state": state, "file_id": info.identity})
        return info
    finally:
        _close(handle)


def copy_no_replace(src: str, dst: str, *, token: StopToken = _NEVER,
                    forbid: frozenset[str] = frozenset()) -> WriteResult:
    """Copia un archivo con `COPY_FILE_FAIL_IF_EXISTS` (y sin seguir enlaces)
    mientras el origen está sostenido sin compartir escritura ni borrado;
    después compara el SHA-256 del destino con el del origen."""
    first = stat_path(src)
    if first.is_dir:
        raise HandsError("unsupported", "solo se copian archivos", detail={"reason": "directory"})
    reject_link(first, allow_hardlink=True)
    _reject_protected(first, forbid)
    source = _open(src, GENERIC_READ | FILE_READ_ATTRIBUTES | SYNCHRONIZE, FILE_SHARE_READ, OPEN_EXISTING,
                   _FILE_FLAGS, label="copy_open")
    try:
        info = file_info(source)
        if info.identity != first.identity or info.is_dir or info.is_reparse:
            raise HandsError("target_changed", "el archivo cambió al abrirlo")
        _, src_sha, src_size = _hash_handle(source, keep=0, token=token)
        token.check()
        k, progress_type = _load_kernel32()

        def _progress(*_args) -> int:
            return PROGRESS_CANCEL if token.stopped else PROGRESS_CONTINUE

        callback = progress_type(_progress)
        if not k.CopyFileExW(src, dst, callback, None, None, COPY_FILE_FAIL_IF_EXISTS | COPY_FILE_COPY_SYMLINK):
            err = _last_error()
            left = _exists(dst) if err not in (ERROR_FILE_EXISTS, ERROR_ALREADY_EXISTS) else False
            raise _fail("copy", err, attempted=left is not False)
        try:
            check = read_file(dst, max_bytes=0, share=SHARE_RW)
        except HandsError as exc:
            raise HandsError("verification_failed", "no se pudo releer la copia", attempted=True,
                             detail={"cause": exc.code}) from None
        if check.info.nlink != 1 or check.sha256 != src_sha or check.size != src_size:
            raise HandsError("verification_failed", "la copia no coincide con el origen", attempted=True)
        return WriteResult(sha256=src_sha, size=src_size, identity=check.info.identity)
    finally:
        _close(source)


def make_dirs(root: str, rel_parts: tuple[str, ...], *, deny: frozenset[str] = frozenset(),
              token: StopToken = _NEVER) -> bool:
    """Crea las carpetas que falten bajo la raíz, sosteniendo cada una antes
    de bajar a la siguiente. Devuelve si la ÚLTIMA se creó ahora."""
    k = _k32()
    with held_chain(root, (), include_target=True, deny=deny) as chain:
        current = chain.target
        handles: list[int] = []
        created_any = False
        created_last = False
        try:
            for part in rel_parts:
                path = current + "\\" + _check_component(part)
                created = False
                try:
                    handle, _ = _hold_dir(path, deny)
                except HandsError as exc:
                    if exc.code == "out_of_scope" and exc.detail.get("reason") == "not_directory":
                        raise HandsError("collision", "ya existe un archivo con ese nombre",
                                         attempted=created_any) from None
                    if exc.code != "not_found":
                        raise HandsError(exc.code, str(exc), attempted=created_any, detail=exc.detail) from None
                    token.check(attempted=created_any)
                    if not k.CreateDirectoryW(path, None):
                        err = _last_error()
                        if err != ERROR_ALREADY_EXISTS:
                            raise _fail("mkdir", err, attempted=created_any) from None
                    else:
                        created = True
                        created_any = True
                    try:
                        handle, _ = _hold_dir(path, deny)
                    except HandsError as again:
                        raise HandsError(again.code, str(again), attempted=created_any, detail=again.detail) from None
                handles.append(handle)
                current = path
                created_last = created
            return created_last
        finally:
            for handle in reversed(handles):
                _close(handle)


# --- Protegidas ----------------------------------------------------------------------------


@dataclass(frozen=True, repr=False)
class Protected:
    """Carpetas protegidas resueltas en el momento de la operación."""

    own: frozenset[str]  # identidades de las carpetas protegidas
    ancestors: frozenset[str]  # identidades de sus antecesores (moverlos las movería)
    real_paths: tuple[str, ...]  # rutas reales «X:\...» en minúsculas plegadas

    def __repr__(self) -> str:
        return f"Protected(n={len(self.own)})"


def protected_identities(roots: tuple[str, ...]) -> Protected:
    """Resuelve las carpetas protegidas por identidad nativa.

    Se abren SIGUIENDO enlaces: si el usuario protege una ruta que es un junction, se
    protege la carpeta real (y los antecesores de ambas rutas). Las que no
    existen se ignoran: el filtro léxico las sigue cubriendo."""
    _require_windows()
    own: set[str] = set()
    ancestors: set[str] = set()
    real_paths: list[str] = []

    def _add_ancestors(drive: str, parts: tuple[str, ...]) -> None:
        for depth in range(len(parts) - 1, -1, -1):
            path = join_long(drive, parts[:depth]) if depth else PREFIX + drive + "\\"
            with contextlib.suppress(HandsError):
                handle = _open(path, _PROBE_ACCESS, SHARE_ALL, OPEN_EXISTING, FILE_FLAG_BACKUP_SEMANTICS,
                               label="protected")
                try:
                    ancestors.add(identity(handle))
                finally:
                    _close(handle)

    for root in roots:
        try:
            drive, parts = split_root(root)
        except HandsError:
            continue
        try:
            handle = _open(join_long(drive, parts), _PROBE_ACCESS, SHARE_ALL, OPEN_EXISTING,
                           FILE_FLAG_BACKUP_SEMANTICS, label="protected")
        except HandsError:
            continue
        try:
            own.add(identity(handle))
            real = _real_path(handle)
        finally:
            _close(handle)
        _add_ancestors(drive, parts)
        # Si la ruta protegida pasa por un enlace, también se protegen los
        # antecesores de la carpeta real (moverlos movería los datos).
        if real is not None:
            real_paths.append((real[0] + "\\" + "\\".join(real[1])).casefold())
            if real != (drive, parts):
                _add_ancestors(*real)
    return Protected(own=frozenset(own), ancestors=frozenset(ancestors), real_paths=tuple(real_paths))


def _real_path(handle: int) -> tuple[str, tuple[str, ...]] | None:
    k = _k32()
    buffer = ctypes.create_unicode_buffer(32_768)
    # FILE_NAME_NORMALIZED | VOLUME_NAME_DOS → «\\?\C:\...»
    if not k.GetFinalPathNameByHandleW(handle, buffer, 32_768, 0x0):
        return None
    text = buffer.value
    if not text.startswith(PREFIX) or not re.match(r"[A-Za-z]:\\", text[len(PREFIX):]):
        return None
    drive = text[len(PREFIX):len(PREFIX) + 2].upper()
    rest = text[len(PREFIX) + 3:]
    parts = tuple(part for part in rest.split("\\") if part)
    return drive, parts


# --- Papelera ------------------------------------------------------------------------------


@dataclass(frozen=True, repr=False)
class RecycleResult:
    info: FileInfo
    total_size: int
    items_before: int
    items_after: int

    def __repr__(self) -> str:
        return f"RecycleResult(items_before={self.items_before}, items_after={self.items_after})"


def query_recycle_bin(drive_root: str) -> tuple[int, int]:
    """(bytes, elementos) de la papelera de esa unidad. Falla si no tiene."""
    _require_windows()
    shell32, _ = _load_shell()
    info = _SHQUERYRBINFO()
    info.cbSize = ctypes.sizeof(info)
    result = shell32.SHQueryRecycleBinW(drive_root, byref(info))
    if result != 0:
        raise HandsError("unsupported", "la unidad no tiene papelera disponible",
                         detail={"reason": "no_recycle_bin", "hresult": int(result) & 0xFFFFFFFF})
    return int(info.i64Size), int(info.i64NumItems)


def recycle_settings(drive_root: str) -> dict[str, int | None]:
    """Lee (solo lectura) si la papelera de la unidad está desactivada, su
    capacidad máxima (MB) y el porcentaje que imponga una directiva. Valores
    ausentes → None (Windows usa sus valores por defecto: papelera activa y
    un porcentaje del volumen)."""
    _require_windows()
    import winreg

    result: dict[str, int | None] = {"nuke_on_delete": None, "max_capacity_mb": None, "no_recycle_files": None,
                                     "policy_percent": None}
    buffer = ctypes.create_unicode_buffer(64)
    if _k32().GetVolumeNameForVolumeMountPointW(drive_root, buffer, 64):
        match = re.search(r"\{[0-9A-Fa-f-]{36}\}", buffer.value)
        if match:
            key = "Software\\Microsoft\\Windows\\CurrentVersion\\Explorer\\BitBucket\\Volume\\" + match.group(0)
            for value_name, slot in (("NukeOnDelete", "nuke_on_delete"), ("MaxCapacity", "max_capacity_mb")):
                with contextlib.suppress(OSError):
                    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as handle:
                        value, kind = winreg.QueryValueEx(handle, value_name)
                        if kind == winreg.REG_DWORD:
                            result[slot] = int(value)
    policy = "Software\\Microsoft\\Windows\\CurrentVersion\\Policies\\Explorer"
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        with contextlib.suppress(OSError):
            with winreg.OpenKey(hive, policy) as handle:
                value, kind = winreg.QueryValueEx(handle, "NoRecycleFiles")
                if kind == winreg.REG_DWORD and int(value):
                    result["no_recycle_files"] = int(value)
        # «Tamaño máximo permitido de la papelera» (porcentaje del volumen).
        with contextlib.suppress(OSError):
            with winreg.OpenKey(hive, policy) as handle:
                value, kind = winreg.QueryValueEx(handle, "RecycleBinSize")
                if kind == winreg.REG_DWORD:
                    current = result["policy_percent"]
                    result["policy_percent"] = int(value) if current is None else min(current, int(value))
    return result


def volume_bytes(drive_root: str) -> int | None:
    """Tamaño total del volumen (visible para este usuario); None si no se sabe."""
    total = c_uint64(0)
    if not _k32().GetDiskFreeSpaceExW(drive_root, None, byref(total), None):
        return None
    return int(total.value) or None


def effective_bin_capacity(settings: dict[str, int | None], volume_total: int | None) -> int | None:
    """Capacidad (bytes) de la papelera de la unidad, estimada a la baja.

    Es el mínimo de lo que se sepa: `MaxCapacity` del registro, el
    porcentaje de una directiva y, si el registro no fija la capacidad, el
    `DEFAULT_BIN_PERCENT` del volumen (Windows nunca usa menos). None = no se
    puede estimar (sin tamaño de volumen): quien llama debe negarse."""
    candidates: list[int] = []
    max_mb = settings.get("max_capacity_mb")
    if max_mb is not None:
        candidates.append(max(0, int(max_mb)) * 1024 * 1024)
    percent = settings.get("policy_percent")
    needs_volume = percent is not None or max_mb is None
    if needs_volume and volume_total is None:
        return None
    if percent is not None:
        candidates.append(volume_total * max(0, min(100, int(percent))) // 100)
    if max_mb is None:
        candidates.append(volume_total * DEFAULT_BIN_PERCENT // 100)
    return min(candidates)


def bin_footprint(total_bytes: int, entries: int) -> int:
    """Estimación a la alza de lo que ocupa en la papelera: los bytes más un
    clúster de holgura por entrada (los archivos pequeños ocupan uno entero)."""
    return total_bytes + max(1, entries) * _CLUSTER_SLACK


def fits_in_bin(total_bytes: int, entries: int, capacity: int) -> bool:
    return bin_footprint(total_bytes, entries) <= capacity * _BIN_USABLE_NUM // _BIN_USABLE_DEN


def tree_size(path: str, handle: int, *, token: StopToken = _NEVER,
              max_entries: int = RECYCLE_MAX_ENTRIES, max_bytes: int = RECYCLE_MAX_BYTES) -> tuple[int, int]:
    """(bytes, entradas) de una carpeta sin seguir enlaces. Un reparse point
    dentro → `out_of_scope`; demasiadas entradas o bytes → `escalation_required`."""
    total = 0
    count = 0
    stats: dict[str, bool] = {}
    for _rel, entry in walk(path, handle, token=token, max_scan_per_dir=max_entries + 1, stats=stats):
        count += 1
        if entry.is_reparse:
            raise HandsError("out_of_scope", "la carpeta contiene enlaces", detail={"reason": "contains_reparse"})
        total += entry.size
        if count > max_entries:
            raise HandsError("escalation_required", "la carpeta tiene demasiadas entradas para la papelera",
                             detail={"reason": "too_many_entries", "limit_entries": max_entries})
        if total > max_bytes:
            raise HandsError("escalation_required", "demasiado grande para la papelera",
                             detail={"reason": "oversized", "limit_bytes": max_bytes})
    if stats.get("incomplete"):
        # Sin medir todo no se puede descartar un borrado definitivo.
        raise HandsError("escalation_required", "no se pudo medir la carpeta completa",
                         detail={"reason": "unmeasurable"})
    return total, count


def _shell_delete(path: str) -> tuple[int, bool]:
    """SHFileOperationW(FO_DELETE) con deshacer; devuelve (código, abortada)."""
    shell32, ole32 = _load_shell()
    hr = ole32.CoInitializeEx(None, 0x2 | 0x4)  # APARTMENTTHREADED | DISABLE_OLE1DDE
    initialized = hr in (0, 1)  # S_OK / S_FALSE
    try:
        source = ctypes.create_unicode_buffer(path + "\0")  # doble terminador
        op = _SHFILEOPSTRUCTW()
        op.hwnd = None
        op.wFunc = _FO_DELETE
        op.pFrom = ctypes.addressof(source)
        op.pTo = None
        op.fFlags = RECYCLE_FLAGS
        op.fAnyOperationsAborted = 0
        code = shell32.SHFileOperationW(byref(op))
        return int(code), bool(op.fAnyOperationsAborted)
    finally:
        if initialized:
            ole32.CoUninitialize()


def recycle(path: str, *, token: StopToken = _NEVER, forbid: frozenset[str] = frozenset(),
            max_bytes: int | None = None) -> RecycleResult:
    """Envía a la papelera un archivo o carpeta y lo comprueba.

    Solo en unidades fijas con papelera consultable; nunca con rutas largas
    (el shell no las admite). Por encima de `RECYCLE_MAX_BYTES`, con la
    papelera desactivada o si no cabe con holgura en la capacidad estimada a
    la baja (`effective_bin_capacity`, también cuando el registro no fija
    `MaxCapacity`) se pide decisión del usuario (`escalation_required`): Windows
    podría borrar para siempre. El shell trabaja sin «archivos conectados»
    (solo se toca el objeto pedido y medido) y, si aun así fuera a destruir
    algo, pregunta en vez de hacerlo en silencio.
    Comprobación: la ruta ya no existe, el objeto sostenido quedó dentro de
    `$Recycle.Bin` y el contador de la papelera de esa unidad subió.
    """
    k = _k32()
    limit = RECYCLE_MAX_BYTES if max_bytes is None else max_bytes
    plain = shell_path(path)
    if len(plain) > SHELL_MAX_PATH or not re.fullmatch(r"[A-Za-z]:\\.+", plain):
        raise HandsError("unsupported", "ruta demasiado larga para la papelera", detail={"reason": "long_path"})
    drive_root = plain[:2].upper() + "\\"
    if int(k.GetDriveTypeW(drive_root)) != DRIVE_FIXED:
        raise HandsError("unsupported", "la unidad no tiene papelera", detail={"reason": "not_fixed_drive"})
    # Solo FILE_READ_ATTRIBUTES: este handle no participa en el reparto, así
    # que no estorba al shell, y después dice dónde quedó el objeto.
    handle = _open(path, _PROBE_ACCESS, SHARE_ALL, OPEN_EXISTING, _DIR_FLAGS, label="recycle_open")
    try:
        info = file_info(handle)
        reject_link(info)
        if info.identity in forbid:
            raise HandsError("policy_denied", "contiene datos protegidos de Shoko", detail={"reason": "protected"})
        if info.is_dir:
            listing, _ = _hold_dir(path, forbid)
            try:
                if identity(listing) != info.identity:
                    raise HandsError("target_changed", "la carpeta cambió al medirla")
                total, inside = tree_size(path, listing, token=token, max_bytes=limit)
            finally:
                _close(listing)
            entries = inside + 1
        else:
            total, entries = info.size, 1
        if total > limit:
            raise HandsError("escalation_required", "demasiado grande para la papelera",
                             detail={"reason": "oversized", "limit_bytes": limit})
        settings = recycle_settings(drive_root)
        if settings.get("nuke_on_delete") or settings.get("no_recycle_files"):
            raise HandsError("escalation_required", "la papelera de la unidad está desactivada",
                             detail={"reason": "recycle_disabled"})
        capacity = effective_bin_capacity(settings, volume_bytes(drive_root))
        if capacity is None:
            raise HandsError("escalation_required", "no se pudo estimar la capacidad de la papelera",
                             detail={"reason": "bin_capacity_unknown"})
        if not fits_in_bin(total, entries, capacity):
            raise HandsError("escalation_required", "no cabe con holgura en la papelera",
                             detail={"reason": "bin_capacity"})
        _bytes_before, before = query_recycle_bin(drive_root)
        token.check()
        code, aborted = _shell_delete(plain)
        if code != 0 or aborted:
            still = holds(path, info.identity)
            attempted = not (still is True and not info.is_dir)
            raise HandsError("io_error", "el shell no pudo enviarlo a la papelera", attempted=attempted,
                             detail={"shell_code": int(code), "aborted": aborted})
        gone = _exists(path)
        try:
            in_bin = _volume_path(handle).split("\\")[1].casefold() == _RECYCLE_DIR
        except (HandsError, IndexError):
            in_bin = False
        try:
            _bytes_after, after = query_recycle_bin(drive_root)
        except HandsError:
            after = before
        if gone is not False or not in_bin or after <= before:
            raise HandsError("verification_failed", "no se pudo comprobar el envío a la papelera", attempted=True,
                             detail={"gone": gone, "in_bin": in_bin, "count_increased": after > before})
        return RecycleResult(info=info, total_size=total, items_before=before, items_after=after)
    finally:
        _close(handle)
