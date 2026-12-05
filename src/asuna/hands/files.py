"""Ruta de archivos de Manos: operaciones acotadas a un espacio de trabajo.

`WorkspaceFiles` implementa `ports.FilesPort`. Cada llamada recibe la raíz del
espacio elegido por el usuario y una ruta RELATIVA; nada fuera de esa raíz es
alcanzable:

- La ruta relativa se valida de forma pura (`validate_rel`, igual en todas las
  plataformas): sin rutas absolutas, unidades, «..», flujos alternos («:»),
  caracteres de control, nombres de dispositivo ni componentes que Windows
  recortaría (punto o espacio final).
- La raíz y el objetivo se comparan con las carpetas protegidas (datos de
  Shoko, persona…): primero de forma léxica y después por identidad nativa,
  así que un alias (mayúsculas, junction, nombre corto) no la esquiva.
- El efecto lo hace `asuna.hands.windows.fileops` bajo una cadena de carpetas
  sostenida con handles, sin seguir enlaces, y se comprueba después:
  «intentado» y «comprobado» nunca se confunden.

Todo el trabajo bloqueante corre en un hilo propio (un solo trabajador): los
métodos públicos son `async`, no bloquean Qt y son seguros ante cancelación.
Nada de lo que se lee o escribe se registra en logs.
"""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import fnmatch
import functools
import logging
import ntpath
import os
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Callable, Literal, TypeVar

from asuna.hands.models import HandsError
from asuna.hands.ports import FileEntry, FileMove, FileWrite
from asuna.hands.sensitive import is_secret_file
from asuna.hands.windows import fileops

logger = logging.getLogger(__name__)

T = TypeVar("T")

# --- Límites ------------------------------------------------------------------

MAX_ROOT_CHARS = 1024
MAX_REL_CHARS = 4000
MAX_COMPONENT_UNITS = 255  # unidades UTF-16, como cuenta Windows
MAX_LIST_ENTRIES = 5000
MAX_SCAN_ENTRIES = 100_000
MAX_READ_BYTES = 16 * 1024 * 1024
MAX_WRITE_BYTES = 8 * 1024 * 1024
SEARCH_MAX_FILE_BYTES = 1024 * 1024
MAX_SEARCH_RESULTS = 1000
SEARCH_MAX_VISITED = 50_000
SEARCH_MAX_FILES_READ = 5000
SEARCH_MAX_TOTAL_BYTES = 256 * 1024 * 1024
SEARCH_SKIP_DIRS = frozenset({".git", "node_modules", ".venv", "__pycache__"})
EXCERPT_CHARS = 200

_CANCEL_WAIT_S = 5.0
_CLOSE_WAIT_S = 10.0

# --- Validación pura --------------------------------------------------------------

_SUPERSCRIPTS = "¹²³"
_RESERVED_NAMES = frozenset({
    "CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$", "CLOCK$",
    *(f"COM{d}" for d in "0123456789" + _SUPERSCRIPTS),
    *(f"LPT{d}" for d in "0123456789" + _SUPERSCRIPTS),
})
_FORBIDDEN_CHARS = frozenset('<>:"|?*')
# Marcas bidireccionales: permitirían disfrazar un nombre en la tarjeta del usuario.
_BIDI_MARKS = frozenset("\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")
_DRIVE_RE = re.compile(r"[A-Za-z]:")
_ROOT_RE = re.compile(r"([A-Za-z]):\\(.*)", re.DOTALL)
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_FILE_ID_RE = re.compile(r"[0-9a-f]{16}:[0-9a-f]{32}")


def _invalid(message: str, reason: str) -> HandsError:
    return HandsError("invalid_args", message, detail={"reason": reason})


def _outside(message: str, reason: str) -> HandsError:
    return HandsError("out_of_scope", message, detail={"reason": reason})


def _has_control(text: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text)


def is_reserved_name(part: str) -> bool:
    """Nombres de dispositivo de Windows, también con extensión («con.txt»,
    «NUL .md») y con dígitos en superíndice («COM¹»)."""
    stem = part.split(".", 1)[0].rstrip(" ").upper()
    return stem in _RESERVED_NAMES


def validate_component(part: str) -> str:
    """Un componente de ruta aceptable en Windows sin normalización."""
    if part == "":
        raise _invalid("componente vacío", "empty_component")
    if part in (".", ".."):
        raise _outside("componente de salto", "dot_component")
    if _has_control(part):
        raise _invalid("caracteres de control", "control_char")
    if ":" in part:
        raise _invalid("flujos alternos o unidades no admitidos", "stream")
    if any(ch in _FORBIDDEN_CHARS for ch in part):
        raise _invalid("carácter no válido en Windows", "forbidden_char")
    if any(ch in _BIDI_MARKS for ch in part):
        raise _invalid("marcas bidireccionales no admitidas", "bidi")
    if part.endswith((".", " ")):
        raise _invalid("Windows recortaría el punto o espacio final", "trailing_dot_space")
    if len(part.encode("utf-16-le", "surrogatepass")) // 2 > MAX_COMPONENT_UNITS:
        raise _invalid("componente demasiado largo", "component_too_long")
    if is_reserved_name(part):
        raise _invalid("nombre de dispositivo reservado", "reserved_name")
    return part


def validate_rel(rel: str) -> tuple[str, ...]:
    """Valida una ruta relativa al espacio y devuelve sus componentes.

    `""` es la raíz. Acepta «/» y «\\» (se normalizan a «/»); una barra final
    se ignora. Rechaza rutas absolutas, unidades, «..» (`out_of_scope`) y todo
    lo que Windows interpretaría distinto de como se escribe (`invalid_args`).
    """
    if not isinstance(rel, str):
        raise _invalid("la ruta relativa debe ser texto", "type")
    if len(rel) > MAX_REL_CHARS:
        raise _invalid("ruta relativa demasiado larga", "too_long")
    if "\x00" in rel:
        raise _invalid("carácter nulo", "control_char")
    if rel == "":
        return ()
    text = rel.replace("\\", "/")
    if text.startswith("/"):
        raise _outside("las rutas absolutas no se admiten", "absolute")
    if _DRIVE_RE.match(text):
        raise _outside("las unidades no se admiten", "drive")
    if text.endswith("/"):
        text = text[:-1]
    if text == "":
        raise _invalid("componente vacío", "empty_component")
    return tuple(validate_component(part) for part in text.split("/"))


def rel_text(parts: tuple[str, ...]) -> str:
    return "/".join(parts)


def validate_root(root: str) -> str:
    """Raíz absoluta de unidad local, en forma canónica `X:\\a\\b`.

    Rechaza UNC, rutas de dispositivo (`\\\\?\\`, `\\\\.\\`) y la raíz de una
    unidad (`out_of_scope`), y cualquier forma relativa o ambigua
    (`invalid_args`). El tipo de unidad (fija o extraíble) lo comprueba el
    adaptador nativo."""
    if not isinstance(root, str):
        raise _invalid("la raíz debe ser texto", "type")
    if not 3 <= len(root) <= MAX_ROOT_CHARS:
        raise _invalid("raíz de longitud no válida", "length")
    if _has_control(root):
        raise _invalid("caracteres de control", "control_char")
    text = root.replace("/", "\\")
    if text.startswith("\\\\"):
        raise _outside("rutas de red o de dispositivo no admitidas", "unc_or_device")
    match = _ROOT_RE.fullmatch(text)
    if not match:
        raise _invalid("la raíz debe ser una ruta absoluta con unidad", "not_absolute")
    rest = match.group(2)
    if rest.endswith("\\"):
        rest = rest[:-1]
    if rest == "":
        raise _outside("la raíz de una unidad no es un espacio válido", "drive_root")
    parts = rest.split("\\")
    for part in parts:
        try:
            validate_component(part)
        except HandsError as exc:
            raise HandsError("invalid_args", "raíz no canónica", detail=exc.detail) from None
    return f"{match.group(1).upper()}:\\" + "\\".join(parts)


def _protected_key(path: str) -> str:
    try:
        return validate_root(path).casefold()
    except HandsError:
        return ntpath.normpath(str(path).replace("/", "\\")).casefold()


def _within(child: str, parent: str) -> bool:
    return child == parent or child.startswith(parent.rstrip("\\") + "\\")


def _bounded(value: Any, low: int, high: int, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise _invalid(f"{name} fuera de rango", name)
    return value


# --- Texto --------------------------------------------------------------------------

_BOMS: tuple[tuple[bytes, str], ...] = (
    (b"\xef\xbb\xbf", "utf-8"),
    (b"\xff\xfe", "utf-16-le"),
    (b"\xfe\xff", "utf-16-be"),
)


def detect_encoding(head: bytes) -> tuple[str, bytes]:
    """(códec, BOM) según los primeros bytes. UTF-8 sin BOM por defecto."""
    if head.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
        raise HandsError("unsupported", "UTF-32 no admitido", detail={"reason": "encoding"})
    for bom, codec in _BOMS:
        if head.startswith(bom):
            return codec, bom
    return "utf-8", b""


def decode_text(data: bytes, *, complete: bool) -> str:
    """Decodifica sin pérdidas o falla: binario (bytes nulos) o texto que no
    es UTF-8/UTF-16 válido → `unsupported`. Si `complete` es False, una
    secuencia cortada al final se descarta en vez de fallar."""
    codec, bom = detect_encoding(data)
    body = data[len(bom):]
    if codec == "utf-8" and b"\x00" in body:
        raise HandsError("unsupported", "archivo binario", detail={"reason": "binary"})
    decoder = codecs.getincrementaldecoder(codec)("strict")
    try:
        text = decoder.decode(body, final=complete)
    except UnicodeDecodeError:
        raise HandsError("unsupported", "el archivo no es texto UTF-8 o UTF-16", detail={"reason": "encoding"}) from None
    if "\x00" in text:
        raise HandsError("unsupported", "archivo binario", detail={"reason": "binary"})
    return text


def encode_like(text: str, head: bytes) -> bytes:
    """Codifica `text` con la misma codificación y BOM que el contenido actual."""
    codec, bom = detect_encoding(head)
    try:
        data = bom + text.encode(codec)
    except UnicodeEncodeError:
        raise _invalid("el texto no se puede codificar", "encoding") from None
    if len(data) > MAX_WRITE_BYTES:
        raise _invalid("texto demasiado grande", "too_large")
    return data


# --- Resultados ----------------------------------------------------------------------


@dataclass(frozen=True, repr=False)
class WorkspaceEntry(FileEntry):
    """`FileEntry` que además marca los reparse points (junctions, enlaces,
    marcadores de nube): se listan, pero no se puede entrar en ellos."""

    reparse: bool = False

    @property
    def listable(self) -> bool:
        return self.is_dir and not self.reparse


class Listing(tuple):
    """Tupla de resultados con la marca `truncated` (se alcanzó un límite)."""

    truncated: bool

    def __new__(cls, items=(), truncated: bool = False):
        obj = super().__new__(cls, items)
        obj.truncated = truncated
        return obj

    def __repr__(self) -> str:
        return f"Listing(n={len(self)}, truncated={self.truncated})"


def _entry(parts: tuple[str, ...], name: str, *, is_dir: bool, size: int, mtime: float, file_id: str,
           reparse: bool) -> WorkspaceEntry:
    return WorkspaceEntry(rel=rel_text(parts), name=name, is_dir=is_dir, size=size, mtime=mtime,
                          file_id=file_id, reparse=reparse)


def _entry_from_dirent(parts: tuple[str, ...], item: fileops.DirEntryInfo) -> WorkspaceEntry:
    return _entry(parts, item.name, is_dir=item.is_dir, size=item.size, mtime=item.mtime,
                  file_id=item.identity, reparse=item.is_reparse)


def _entry_from_info(parts: tuple[str, ...], name: str, info: fileops.FileInfo, size: int | None = None) -> WorkspaceEntry:
    return _entry(parts, name, is_dir=info.is_dir, size=info.size if size is None else size,
                  mtime=info.mtime, file_id=info.identity, reparse=info.is_reparse)


def _find_line(text: str, needle: str) -> tuple[int, str] | None:
    for number, line in enumerate(text.splitlines(), start=1):
        if needle in line.casefold():
            return number, line.strip()[:EXCERPT_CHARS]
    return None


# --- Adaptador -------------------------------------------------------------------------


class WorkspaceFiles:
    """`FilesPort` de Windows. `protected_roots` son carpetas en las que Manos
    nunca entra ni actúa (datos de Shoko, persona…), aunque estén dentro de un
    espacio autorizado. Construirlo no inicia nada."""

    def __init__(self, *, protected_roots: tuple[str, ...] = ()) -> None:
        canonical: list[str] = []
        for path in protected_roots:
            with contextlib.suppress(HandsError):
                canonical.append(validate_root(path))
        self._protected_canon = tuple(canonical)
        self._protected_keys = tuple(_protected_key(path) for path in protected_roots)
        self._stop = threading.Event()
        self._executor: ThreadPoolExecutor | None = None
        self._executor_lock = threading.Lock()
        self._inflight: set[asyncio.Future] = set()
        self._closed = False

    def __repr__(self) -> str:
        return f"WorkspaceFiles(protected={len(self._protected_keys)}, closed={self._closed})"

    # -- parada y ciclo de vida --

    async def stop(self) -> None:
        """Interruptor global: ninguna operación inicia su efecto después y
        los bucles largos (hash, búsqueda, copia) se cortan. No espera."""
        self._stop.set()

    async def reset_stop(self) -> None:
        """Rearma el adaptador tras una parada (no tras `close`)."""
        if not self._closed:
            self._stop.clear()

    @property
    def stopped(self) -> bool:
        return self._stop.is_set()

    async def close(self) -> None:
        """Detiene, espera acotadamente lo que está en curso y apaga el hilo
        propio. Idempotente."""
        self._closed = True
        self._stop.set()
        pending = [future for future in self._inflight if not future.done()]
        if pending:
            await asyncio.wait(pending, timeout=_CLOSE_WAIT_S)
        with self._executor_lock:
            executor, self._executor = self._executor, None
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)

    def _get_executor(self) -> ThreadPoolExecutor:
        with self._executor_lock:
            if self._executor is None:
                self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="asuna-hands-files")
            return self._executor

    @staticmethod
    def _guarded(fn: Callable[[fileops.StopToken], T], token: fileops.StopToken) -> T:
        try:
            return fn(token)
        except HandsError as exc:
            logger.debug("archivos: operación terminó con %s", exc.code)
            raise
        except Exception as exc:  # noqa: BLE001 - frontera del hilo: nada sin tipar sale
            logger.warning("archivos: error inesperado %s", type(exc).__name__)
            raise HandsError("internal", "error interno de archivos", attempted=True) from None

    async def _run(self, fn: Callable[[fileops.StopToken], T]) -> T:
        if self._closed:
            raise HandsError("stopped", "el adaptador de archivos está cerrado", detail={"reason": "closed"})
        if os.name != "nt":
            raise HandsError("unavailable_platform", "la ruta de archivos solo está probada en Windows")
        token = fileops.StopToken(self._stop)
        loop = asyncio.get_running_loop()
        future = loop.run_in_executor(self._get_executor(), functools.partial(self._guarded, fn, token))
        self._inflight.add(future)
        future.add_done_callback(self._inflight.discard)
        try:
            return await asyncio.shield(future)
        except asyncio.CancelledError:
            # Lo que aún no llegó a su efecto se aborta; lo que ya empezó
            # termina y se comprueba. Espera acotada y la cancelación sigue.
            token.cancel()
            try:
                await asyncio.wait({future}, timeout=_CANCEL_WAIT_S)
            finally:
                _consume(future)
            raise

    # -- política léxica de protegidas --

    def _lexical(self, root: str, parts: tuple[str, ...], *, ancestors_too: bool = False) -> None:
        target = (root + ("\\" + "\\".join(parts) if parts else "")).casefold()
        for key in self._protected_keys:
            if _within(target, key) or (ancestors_too and _within(key, target)):
                raise HandsError("policy_denied", "carpeta protegida de Shoko", detail={"reason": "protected"})

    def _deny(self) -> fileops.Protected:
        return fileops.protected_identities(self._protected_canon)

    def _links_into_protected(self, path: str, protected: fileops.Protected) -> bool:
        """¿Algún otro nombre (enlace duro) del archivo vive en una carpeta
        protegida? Leerlo sería leer datos de Shoko por la puerta de atrás."""
        keys = self._protected_keys + protected.real_paths
        if not keys:
            return False
        drive = path[len(fileops.PREFIX):len(fileops.PREFIX) + 2]
        for name in fileops.link_names(path):
            full = (drive + name).casefold()
            if any(_within(full, key) for key in keys):
                return True
        return False

    def _deny_protected_links(self, path: str, nlink: int, protected: fileops.Protected) -> None:
        if nlink > 1 and self._links_into_protected(path, protected):
            raise HandsError("policy_denied", "enlace duro a datos protegidos de Shoko",
                             detail={"reason": "protected_link"})

    # -- lectura --

    async def list_dir(self, root: str, rel: str = "", *, max_entries: int = 500) -> tuple[FileEntry, ...]:
        root_c = validate_root(root)
        parts = validate_rel(rel)
        limit = _bounded(max_entries, 1, MAX_LIST_ENTRIES, "max_entries")
        self._lexical(root_c, parts)

        def work(token: fileops.StopToken) -> Listing:
            token.check()
            deny = self._deny().own
            with fileops.held_chain(root_c, parts, include_target=True, deny=deny) as chain:
                items, scan_truncated = fileops.list_handle(chain.target_handle, max_scan=MAX_SCAN_ENTRIES,
                                                            token=token)
            items.sort(key=lambda item: (not item.is_dir, item.name.casefold(), item.name))
            entries = [_entry_from_dirent(parts + (item.name,), item) for item in items[:limit]]
            return Listing(entries, truncated=scan_truncated or len(items) > limit)

        return await self._run(work)

    async def stat(self, root: str, rel: str) -> FileEntry:
        root_c = validate_root(root)
        parts = validate_rel(rel)
        self._lexical(root_c, parts)

        def work(token: fileops.StopToken) -> WorkspaceEntry:
            token.check()
            deny = self._deny().own
            with fileops.held_chain(root_c, parts, deny=deny) as chain:
                info, name = fileops.probe(chain.target)
            if info.identity in deny:
                raise HandsError("policy_denied", "carpeta protegida de Shoko", detail={"reason": "protected"})
            return _entry_from_info(parts, name, info)

        return await self._run(work)

    async def read_text(self, root: str, rel: str, *, max_bytes: int = 262_144) -> tuple[str, str, bool]:
        root_c = validate_root(root)
        parts = validate_rel(rel)
        limit = _bounded(max_bytes, 1, MAX_READ_BYTES, "max_bytes")
        self._lexical(root_c, parts)

        def work(token: fileops.StopToken) -> tuple[str, str, bool]:
            token.check()
            protected = self._deny()
            with fileops.held_chain(root_c, parts, deny=protected.own) as chain:
                result = fileops.read_file(chain.target, max_bytes=limit, token=token, forbid=protected.own)
                self._deny_protected_links(chain.target, result.info.nlink, protected)
            return decode_text(result.head, complete=not result.truncated), result.sha256, result.truncated

        return await self._run(work)

    async def read_bytes(self, root: str, rel: str, *, max_bytes: int = MAX_READ_BYTES) -> tuple[bytes, str, bool]:
        """Same identity/link/protected-file guards as text reads, without decoding."""
        root_c = validate_root(root)
        parts = validate_rel(rel)
        limit = _bounded(max_bytes, 1, MAX_READ_BYTES, "max_bytes")
        self._lexical(root_c, parts)

        def work(token: fileops.StopToken):
            token.check()
            protected = self._deny()
            with fileops.held_chain(root_c, parts, deny=protected.own) as chain:
                result = fileops.read_file(chain.target, max_bytes=limit, token=token, forbid=protected.own)
                self._deny_protected_links(chain.target, result.info.nlink, protected)
            return result.head, result.sha256, result.truncated

        return await self._run(work)

    # -- escritura --

    async def write_text(self, root: str, rel: str, text: str, *, expected_sha256: str | None) -> FileWrite:
        root_c = validate_root(root)
        parts = validate_rel(rel)
        if not parts:
            raise _invalid("hace falta un nombre de archivo", "root_target")
        if not isinstance(text, str):
            raise _invalid("el contenido debe ser texto", "type")
        expected = None
        if expected_sha256 is not None:
            if not isinstance(expected_sha256, str) or not _SHA256_RE.fullmatch(expected_sha256.lower()):
                raise _invalid("huella SHA-256 no válida", "sha256")
            expected = expected_sha256.lower()
        data = encode_like(text, b"") if expected is None else None
        self._lexical(root_c, parts)

        def work(token: fileops.StopToken) -> FileWrite:
            token.check()
            deny = self._deny().own
            with fileops.held_chain(root_c, parts, deny=deny) as chain:
                if expected is None:
                    created = fileops.create_exclusive(chain.target, data, token=token)
                    return FileWrite(rel=rel_text(parts), sha256=created.sha256, size=created.size, created=True)
                replaced = fileops.replace_atomic(chain.target, functools.partial(encode_like, text), expected,
                                                  token=token, forbid=deny)
            return FileWrite(rel=rel_text(parts), sha256=replaced.sha256, size=replaced.size, created=False,
                             previous_sha256=replaced.previous_sha256)

        return await self._run(work)

    async def mkdir(self, root: str, rel: str) -> bool:
        root_c = validate_root(root)
        parts = validate_rel(rel)
        self._lexical(root_c, parts)

        def work(token: fileops.StopToken) -> bool:
            token.check()
            return fileops.make_dirs(root_c, parts, deny=self._deny().own, token=token)

        return await self._run(work)

    def _pair(self, root: str, src_rel: str, dst_rel: str) -> tuple[str, tuple[str, ...], tuple[str, ...]]:
        root_c = validate_root(root)
        src = validate_rel(src_rel)
        dst = validate_rel(dst_rel)
        if not src or not dst:
            raise _invalid("origen y destino deben estar dentro del espacio, no ser su raíz", "root_target")
        if src == dst:
            raise _invalid("origen y destino son la misma ruta", "same_path")
        folded_src = tuple(part.casefold() for part in src)
        folded_dst = tuple(part.casefold() for part in dst)
        if len(dst) > len(src) and folded_dst[:len(src)] == folded_src:
            raise _invalid("no se puede mover una carpeta dentro de sí misma", "into_itself")
        return root_c, src, dst

    async def move(self, root: str, src_rel: str, dst_rel: str) -> FileMove:
        root_c, src, dst = self._pair(root, src_rel, dst_rel)
        self._lexical(root_c, src, ancestors_too=True)
        self._lexical(root_c, dst)

        def work(token: fileops.StopToken) -> FileMove:
            token.check()
            protected = self._deny()
            with fileops.held_chain(root_c, src, deny=protected.own) as source, \
                    fileops.held_chain(root_c, dst, deny=protected.own) as target:
                info = fileops.move_no_replace(source.target, target.target, token=token,
                                               forbid=protected.own | protected.ancestors)
            return FileMove(src_rel=rel_text(src), dst_rel=rel_text(dst), file_id=info.identity,
                            size=info.size, is_dir=info.is_dir)

        return await self._run(work)

    async def copy(self, root: str, src_rel: str, dst_rel: str) -> FileWrite:
        root_c, src, dst = self._pair(root, src_rel, dst_rel)
        self._lexical(root_c, src)
        self._lexical(root_c, dst)

        def work(token: fileops.StopToken) -> FileWrite:
            token.check()
            protected = self._deny()
            with fileops.held_chain(root_c, src, deny=protected.own) as source, \
                    fileops.held_chain(root_c, dst, deny=protected.own) as target:
                first = fileops.stat_path(source.target)
                self._deny_protected_links(source.target, first.nlink, protected)
                result = fileops.copy_no_replace(source.target, target.target, token=token, forbid=protected.own)
            return FileWrite(rel=rel_text(dst), sha256=result.sha256, size=result.size, created=True)

        return await self._run(work)

    async def trash(self, root: str, rel: str) -> FileEntry:
        root_c = validate_root(root)
        parts = validate_rel(rel)
        if not parts:
            raise _invalid("no se puede enviar la raíz del espacio a la papelera", "root_target")
        self._lexical(root_c, parts, ancestors_too=True)

        def work(token: fileops.StopToken) -> WorkspaceEntry:
            token.check()
            protected = self._deny()
            with fileops.held_chain(root_c, parts, deny=protected.own) as chain:
                result = fileops.recycle(chain.target, token=token, forbid=protected.own | protected.ancestors)
            return _entry_from_info(parts, parts[-1], result.info, size=result.total_size)

        return await self._run(work)

    # -- comprobación --

    async def verify_move(self, root: str, move: FileMove) -> Literal["done", "not_done", "unknown"]:
        if not isinstance(move, FileMove):
            raise _invalid("se esperaba un FileMove", "type")
        if not isinstance(move.file_id, str) or not _FILE_ID_RE.fullmatch(move.file_id):
            raise _invalid("identidad de archivo no válida", "file_id")
        root_c, src, dst = self._pair(root, move.src_rel, move.dst_rel)
        self._lexical(root_c, src)
        self._lexical(root_c, dst)

        def work(token: fileops.StopToken) -> Literal["done", "not_done", "unknown"]:
            token.check()
            deny = self._deny().own
            with contextlib.ExitStack() as stack:
                sides: dict[str, bool | None] = {}
                for side, parts in (("src", src), ("dst", dst)):
                    try:
                        chain = stack.enter_context(fileops.held_chain(root_c, parts, deny=deny))
                    except HandsError as exc:
                        if exc.code in ("policy_denied", "stopped"):
                            raise
                        # Sin carpeta padre el objeto no puede estar ahí.
                        sides[side] = False if exc.code == "not_found" else None
                        continue
                    sides[side] = fileops.holds(chain.target, move.file_id)
                return fileops.decide_state(sides["src"], sides["dst"])

        return await self._run(work)

    # -- búsqueda --

    async def search(self, root: str, *, pattern: str | None = None, glob: str | None = None,
                     max_results: int = 200) -> tuple[dict[str, Any], ...]:
        root_c = validate_root(root)
        limit = _bounded(max_results, 1, MAX_SEARCH_RESULTS, "max_results")
        if pattern is None and glob is None:
            raise _invalid("hace falta un patrón o un glob", "no_criteria")
        needle = None
        if pattern is not None:
            if not isinstance(pattern, str) or not 1 <= len(pattern) <= 200 or _has_control(pattern):
                raise _invalid("patrón no válido", "pattern")
            needle = pattern.casefold()
        glob_cf = None
        if glob is not None:
            if not isinstance(glob, str) or not 1 <= len(glob) <= 300 or _has_control(glob):
                raise _invalid("glob no válido", "glob")
            glob_cf = glob.replace("\\", "/").casefold()
        self._lexical(root_c, ())

        def skip(name: str) -> bool:
            return name.casefold() in SEARCH_SKIP_DIRS

        def work(token: fileops.StopToken) -> Listing:
            token.check()
            protected = self._deny()
            deny = protected.own
            hits: list[dict[str, Any]] = []
            truncated = False
            visited = files_read = bytes_read = 0
            stats: dict[str, bool] = {}
            with fileops.held_chain(root_c, (), include_target=True, deny=deny) as chain:
                walker = fileops.walk(chain.target, chain.target_handle, token=token, skip_dir=skip, deny=deny,
                                      stats=stats)
                try:
                    for parts, item in walker:
                        visited += 1
                        if visited > SEARCH_MAX_VISITED:
                            truncated = True
                            break
                        rel = rel_text(parts)
                        if glob_cf is not None and not fnmatch.fnmatchcase(rel.casefold(), glob_cf):
                            continue
                        hit: dict[str, Any] = {
                            "rel": rel, "name": item.name, "is_dir": item.is_dir, "reparse": item.is_reparse,
                            "size": item.size, "file_id": item.identity, "match": "path", "line": None,
                            "excerpt": None,
                        }
                        if needle is not None:
                            if item.is_dir or item.is_reparse or item.size > SEARCH_MAX_FILE_BYTES:
                                continue
                            if is_secret_file(rel):
                                continue  # credenciales: ni se abren ni se busca dentro
                            if files_read >= SEARCH_MAX_FILES_READ or bytes_read >= SEARCH_MAX_TOTAL_BYTES:
                                truncated = True
                                break
                            files_read += 1
                            path = chain.target + "\\" + "\\".join(parts)
                            try:
                                result = fileops.read_file(path, max_bytes=SEARCH_MAX_FILE_BYTES, token=token,
                                                           expect_identity=item.identity, forbid=deny)
                                bytes_read += result.size
                                if result.truncated:
                                    continue
                                if result.info.nlink > 1 and self._links_into_protected(path, protected):
                                    continue
                                found = _find_line(decode_text(result.head, complete=True), needle)
                            except HandsError as exc:
                                if exc.code == "stopped":
                                    raise
                                continue
                            if found is None:
                                continue
                            hit.update(match="content", line=found[0], excerpt=found[1])
                        hits.append(hit)
                        if len(hits) >= limit:
                            truncated = True
                            break
                finally:
                    walker.close()
            # «truncated» = puede haber más resultados: límite alcanzado o una
            # carpeta que no se pudo recorrer.
            return Listing(hits, truncated=truncated or bool(stats.get("incomplete")))

        return await self._run(work)


def _consume(future: asyncio.Future) -> None:
    """Recoge la excepción de un trabajo abandonado para que no quede como
    «excepción nunca recuperada»."""

    def _retrieve(done: asyncio.Future) -> None:
        if not done.cancelled():
            done.exception()

    if future.done():
        _retrieve(future)
    else:
        future.add_done_callback(_retrieve)
