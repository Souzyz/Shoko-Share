"""Windows handle-based Markdown export; no shell, overwrite or deletion.

Every ancestor is held without FILE_SHARE_WRITE/DELETE, blocking replacement/rename
while it is checked and used. Reparse points are opened themselves and rejected.
CREATE_NEW reserves the final filename atomically; it never follows an existing
link or truncates someone else's file. Other platforms fail closed for now.
"""
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import stat
from threading import Event

from .models import ExportError


@dataclass(frozen=True)
class FileResult:
    status: str
    identity: str | None = None
    sha256: str | None = None
    byte_count: int = 0


def validate_filename(filename: str, limit: int) -> None:
    reserved = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$", *(f"COM{i}" for i in range(10)), *(f"LPT{i}" for i in range(10))}
    if (not isinstance(filename, str) or not 4 <= len(filename) <= limit
            or filename != filename.strip() or filename.endswith((".", " "))
            or filename.startswith(".") or not filename.lower().endswith(".md")
            or re.search(r'[<>:"/\\|?*\x00-\x1f]', filename)
            or filename.split(".", 1)[0].upper() in reserved
            or any(c in filename for c in ("¹", "²", "³"))):
        raise ExportError("Elige un nombre sencillo terminado en .md, sin carpetas ni caracteres especiales.")


def _identity(value) -> str:
    return f"{value.st_dev}:{value.st_ino}"


def _api():
    if os.name != "nt":
        raise ExportError("La exportación con protección de carpetas está disponible en Windows por ahora.")
    import ctypes
    from ctypes import wintypes
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.CreateFileW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                               wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    api.CreateFileW.restype = wintypes.HANDLE
    api.CloseHandle.argtypes = (wintypes.HANDLE,)
    api.CloseHandle.restype = wintypes.BOOL
    api.GetDriveTypeW.argtypes = (wintypes.LPCWSTR,)
    api.GetDriveTypeW.restype = wintypes.UINT
    return api


def _open(api, path: Path, access: int, share: int, disposition: int, flags: int):
    import ctypes
    handle = api.CreateFileW(str(path), access, share, None, disposition, flags, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    return handle


@contextmanager
def guarded_folder(folder: Path, expected_identity: str | None = None):
    api = _api()
    text = str(folder)
    if (not folder.is_absolute() or not re.fullmatch(r"[A-Za-z]:", folder.drive)
            or len(folder.parts) < 2 or len(text) > 220 or ".." in folder.parts
            or api.GetDriveTypeW(folder.anchor) not in (2, 3)):
        raise ExportError("Elige una carpeta local existente, fuera de la raíz de la unidad.")
    handles = []
    try:
        # Anchor first: a later component cannot replace an earlier directory.
        for parent in [*reversed(folder.parents), folder]:
            # FILE_LIST_DIRECTORY participates in Windows sharing checks.
            # FILE_READ_ATTRIBUTES alone does NOT prevent a directory rename,
            # even when FILE_SHARE_DELETE is omitted (native regression).
            handle = _open(api, parent, 0x1, 0x1, 3, 0x02000000 | 0x00200000)
            handles.append(handle)
            value = parent.lstat()
            if value.st_file_attributes & 0x400 or not stat.S_ISDIR(value.st_mode):
                raise ExportError("La carpeta o uno de sus padres es un enlace. Elige una carpeta directa.")
        value = folder.lstat()
        identity = _identity(value)
        if expected_identity is not None and identity != expected_identity:
            raise ExportError("La carpeta elegida cambió. Revisa otra vez el destino.")
        yield identity
    except OSError:
        raise ExportError("No pude asegurar el acceso a esa carpeta. Revisa el destino y sus permisos.") from None
    finally:
        for handle in reversed(handles):
            api.CloseHandle(handle)


def inspect_folder(folder: Path) -> tuple[str, str]:
    with guarded_folder(folder) as identity:
        return str(folder), identity


@contextmanager
def _file(path: Path, *, create: bool):
    import msvcrt
    api = _api()
    handle = _open(api, path, 0xC0000000 if create else 0x80000000,
                   0 if create else 1, 1 if create else 3, 0x80 | 0x00200000)
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDWR | os.O_BINARY if create else os.O_RDONLY | os.O_BINARY)
    except BaseException:
        api.CloseHandle(handle)
        raise
    with os.fdopen(fd, "w+b" if create else "rb") as stream:
        value = os.fstat(stream.fileno())
        if value.st_file_attributes & 0x400 or not stat.S_ISREG(value.st_mode) or value.st_nlink != 1:
            raise ExportError("El destino es un enlace o un archivo especial; no se ha modificado.")
        yield stream


def create_markdown(folder: Path, filename: str, folder_identity: str, content: bytes, stop: Event) -> FileResult:
    with guarded_folder(folder, folder_identity):
        if stop.is_set():
            return FileResult("cancelled")
        try:
            with _file(folder / filename, create=True) as stream:
                # Creation is the commit point. Finish/verify this small bounded
                # write even if cancellation arrives now; never claim rollback.
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
                stream.seek(0)
                observed = stream.read(len(content) + 1)
                value = os.fstat(stream.fileno())
                if observed != content:
                    return FileResult("ambiguous")
                return FileResult("created", _identity(value), hashlib.sha256(observed).hexdigest(), len(observed))
        except FileExistsError:
            return FileResult("conflict")
        except OSError:
            return FileResult("ambiguous")


def verify_markdown(folder: Path, filename: str, folder_identity: str, expected_hash: str,
                    expected_size: int, file_identity: str | None) -> FileResult:
    with guarded_folder(folder, folder_identity):
        try:
            with _file(folder / filename, create=False) as stream:
                value = os.fstat(stream.fileno())
                identity = _identity(value)
                if value.st_size != expected_size or (file_identity and identity != file_identity):
                    return FileResult("conflict")
                content = stream.read(expected_size + 1)
                digest = hashlib.sha256(content).hexdigest()
                return FileResult("verified" if digest == expected_hash else "conflict", identity, digest, len(content))
        except FileNotFoundError:
            return FileResult("missing")
        except OSError:
            return FileResult("ambiguous")
