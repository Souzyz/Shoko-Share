"""Gestor de procesos de Manos: comandos y servidores dentro de Job Objects.

`ProcessManager` implementa `ports.TerminalPort` en Windows (en otras
plataformas cada método lanza `HandsError("unavailable_platform")`, salvo
`close()`, que no tiene nada que cerrar). Crear el gestor no arranca nada.

Cómo se lanza cada proceso:
- La línea de comando se arma a mano y se pasa tal cual a CreateProcess:
  - powershell: `powershell.exe -NoLogo -NoProfile -NonInteractive -Command
    <comando>` (sin `-ExecutionPolicy`), con el ejecutable del directorio del
    sistema;
  - cmd: `cmd.exe /d /s /c "<comando>"` exacto (con /s cmd quita solo las
    comillas exteriores; `list2cmdline` escaparía las comillas internas con
    barras que cmd no entiende y ejecutaría otra cosa distinta de lo que
    revisó el clasificador);
  - none: argv de Windows (`split_windows_argv`), sin shell; solo programas
    `.exe`/`.com` resueltos con el PATH del hijo (nunca con el directorio
    actual de Shoko); un `.bat`/`.cmd`/`.ps1` pide un shell explícito.
- El entorno del hijo es el de Shoko sin `ASUNA_*` ni variables con API_KEY,
  TOKEN, SECRET, PASSWORD, MASTER_KEY (y parecidas).
- El hijo nace suspendido (CREATE_SUSPENDED | CREATE_NO_WINDOW |
  CREATE_NEW_PROCESS_GROUP), entra en un Job nuevo con kill-on-close y solo
  entonces se reanuda: ningún nieto puede escapar del Job.
- La creación ocurre en un hilo del gestor y la salida se lee con hilos
  propios: el bucle de Qt/asyncio nunca se bloquea.

`run` no deja procesos vivos: al terminar el proceso principal se termina lo
que quede en su Job. Los servidores (`start_service`) siguen vivos hasta
`stop_service`, `stop_owned` o `close`, con un registro circular de 64 KiB.
Terminar significa: tomar un HANDLE de cada proceso del Job, terminar el Job
y esperar a que cada HANDLE quede señalado (la cuenta de procesos activos
baja antes de que salgan de verdad, así que no sirve como prueba).

Servidores y puertos: cada `ServiceInfo` lleva `listening_ports`, los puertos
TCP en escucha (cualquier dirección, IPv4 o IPv6) de cualquier proceso del
Job del servidor, según la tabla de TCP del sistema cruzada con los pids del
Job; `ports_observed=False` si no se pudo leer. Un puerto que otro proceso
tenía ocupado nunca aparece. La disponibilidad por puerto o URL exige que
quien escucha sea del Job; con `log_regex`, si la línea que coincide anuncia
una URL local (`http://127.0.0.1:8000/`), el servidor solo está listo cuando
su Job escucha en ese puerto (Django la anuncia antes de abrirlo).

El Job no permite `CREATE_BREAKAWAY_FROM_JOB`: un hijo que lo pide recibe
«acceso denegado», y si un Job anidado propio del hijo (p. ej. el lanzador
de un venv) sí lo permite, el nieto sale solo de ese Job anidado y sigue en
el nuestro.

Alias de ejecución de apps: `python` suele resolverse a
`%LOCALAPPDATA%\\Microsoft\\WindowsApps\\python.exe` (instalador de Python o
Tienda), un punto de reanálisis IO_REPARSE_TAG_APPEXECLINK que activa un
paquete. El proceso resultante nace FUERA del Job, con el padre suplantado
(el proceso que lo pidió), y el intérprete real que lanza también. No se
resuelve el alias por adelantado (su destino vive en la carpeta protegida
del paquete y necesita la identidad del paquete); en su lugar, cada proceso
lanzado lleva un `jobs.ProcessTree` que sigue esos descendientes por la
cadena de padres (identidad y orden de creación comprobados, HANDLE
retenido contra la reutilización de pids), los cuenta como vivos, incluye
sus puertos en `listening_ports` y los termina con el Job (plazo, cancelación,
stop, stop_owned, close).

Salida: cada flujo se decodifica como UTF-8 si lo es; si no, línea por línea
con la página de códigos heredada que mejor se lee (OEM, la de PowerShell 5.1
y cmd hacia una tubería, o ANSI, la de p. ej. Python sin PYTHONIOENCODING).
Antes de devolverla se redactan los valores de las variables de entorno de
Shoko con forma de secreto (las mismas que se le quitan al hijo) y los
secretos conocidos que se pasen al gestor. La redacción por forma (claves,
tokens, correos…) la hace el núcleo al guardar u observar la salida.

Límites: lo que un proceso del árbol pide a otro programa que ya existe queda
fuera del Job y no se termina: abrir por asociación (ShellExecute de una URL
o un documento, que puede reutilizar el navegador ya abierto del usuario;
`explorer <archivo>`), servidores COM fuera de proceso, WMI
(`Win32_Process.Create`) o el Programador de tareas. El clasificador de
comandos escala esos casos. Un nieto que pide su propia consola
(`start` de cmd, `CREATE_NEW_CONSOLE`) sí abre una ventana visible. Si otro
código del proceso de Shoko lanza procesos que heredan todos los HANDLEs,
pueden quedarse con una copia de nuestras tuberías: `run` no espera a los
lectores más de 5 s, pero esos hilos siguen hasta que ese proceso termine.
La decodificación heredada es una heurística.

Nada de este módulo registra comandos, rutas ni salidas en los logs.
"""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import html
import ipaddress
import itertools
import logging
import math
import os
import re
import secrets
import socket
import struct
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Iterable, Literal, Mapping
from urllib.parse import urlsplit

import httpx

from asuna.hands.commands import SECRET_ENV_MARKERS, is_secret_env_name, split_windows_argv
from asuna.hands.models import HandsError
from asuna.hands.ports import CommandResult, ReadySpec, ServiceInfo
from asuna.hands.windows import jobs  # importable en cualquier plataforma; sus llamadas fallan cerrado
from asuna.security.redaction import REDACTED

logger = logging.getLogger(__name__)

ShellName = Literal["powershell", "cmd", "none"]

# Se lee en cada llamada (las pruebas lo cambian para simular otra plataforma).
_PLATFORM = os.name

MAX_SERVICES = 4
LOG_RING_BYTES = 65_536
READY_POLL_S = 0.25
ALIVE_READY_S = 3.0
STOP_WAIT_S = 5.0
READERS_WAIT_S = 5.0
MAX_COMMAND_CHARS = 30_000
MAX_COMMAND_LINE = 32_000
MIN_OUTPUT_BYTES = 256
MAX_OUTPUT_BYTES = 16 * 1024 * 1024
MAX_RUN_TIMEOUT_S = 14_400.0
MAX_SERVICE_TIMEOUT_S = 1_800.0
MAX_HTTP_TIMEOUT_S = 120.0
HTTP_BODY_CAP = 1_048_576
LOG_TAIL_BYTES = 8_192
MAX_FINISHED_SERVICES = 16
MIN_SECRET_CHARS = 8
INLINE_DECODE_BYTES = 1_048_576  # más que esto se decodifica en un hilo
SAMPLE_BYTES = 65_536

CREATE_SUSPENDED = 0x00000004
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_NO_WINDOW = 0x08000000
_CREATION_FLAGS = CREATE_SUSPENDED | CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP

_SHELLS = ("powershell", "cmd", "none")
_RUNNABLE_EXTS = (".exe", ".com")


# --- Utilidades puras -------------------------------------------------------


def child_environment(base: Mapping[str, str] | None = None) -> dict[str, str]:
    """Entorno del hijo: el de Shoko sin `ASUNA_*` ni secretos."""
    source = os.environ if base is None else base
    return {key: value for key, value in source.items() if not is_secret_env_name(key)}


def secret_env_values(base: Mapping[str, str] | None = None) -> tuple[str, ...]:
    """Valores de las variables de Shoko cuyo NOMBRE tiene forma de secreto
    (API_KEY, TOKEN, SECRET…, también dentro de `ASUNA_*`). No incluye el
    resto de la configuración `ASUNA_*` (niveles de log, rutas, URLs): se le
    quita al hijo, pero redactarla de la salida solo destruiría información.
    Más largos primero, para no dejar restos de un secreto dentro de otro."""
    source = os.environ if base is None else base
    found: set[str] = set()
    for key, value in source.items():
        upper = key.upper()
        if not any(marker in upper for marker in SECRET_ENV_MARKERS):
            continue
        value = value.strip()
        if len(value) >= MIN_SECRET_CHARS and value.lower() not in ("true", "false", "none", "null"):
            found.add(value)
    return tuple(sorted(found, key=len, reverse=True))


def _clean_secrets(values: Iterable[str]) -> tuple[str, ...]:
    found = {v.strip() for v in values if isinstance(v, str) and len(v.strip()) >= MIN_SECRET_CHARS}
    return tuple(sorted(found, key=len, reverse=True))


def redact_known(text: str, secrets_: tuple[str, ...]) -> str:
    """Sustituye cada secreto conocido por la marca de redacción del núcleo."""
    for value in secrets_:
        if value in text:
            text = text.replace(value, REDACTED)
    return text


# --- Decodificación de la salida -----------------------------------------------

_FALLBACK_CODEPAGES = ("cp850", "cp1252")
_CODEPAGES: tuple[str, ...] | None = None
_STRONG_LOWER = frozenset("áéíóúñüàèìòùâêîôûäëïöç")
_STRONG_OTHER = frozenset("ÁÉÍÓÚÑÜ¿¡")
_TYPOGRAPHIC = frozenset("‘’“”–—…•€«»°·")


def legacy_codepages() -> tuple[str, ...]:
    """Páginas de códigos heredadas de este Windows, en orden de preferencia
    ante un empate: OEM (PowerShell 5.1 y cmd escriben así a una tubería) y
    ANSI (muchos programas, p. ej. Python sin PYTHONIOENCODING)."""
    global _CODEPAGES
    if _CODEPAGES is None:
        found: list[str] = []
        if _PLATFORM == "nt":
            try:
                import ctypes

                kernel = ctypes.WinDLL("kernel32")
                kernel.GetOEMCP.restype = ctypes.c_uint
                kernel.GetACP.restype = ctypes.c_uint
                numbers = (kernel.GetOEMCP(), kernel.GetACP())
            except (OSError, AttributeError):
                numbers = ()
            for number in numbers:
                name = f"cp{int(number)}"
                try:
                    codecs.lookup(name)
                except LookupError:
                    continue
                found.append(name)
        _CODEPAGES = tuple(dict.fromkeys(found)) or _FALLBACK_CODEPAGES
    return _CODEPAGES


def _readability(text: str) -> int:
    """Qué tan legible queda un texto no ASCII: letras acentuadas comunes
    suman; símbolos raros y caracteres de reemplazo restan."""
    score = 0
    for ch in text:
        if ch < "\x80":
            continue
        if ch == "�":
            score -= 4
        elif ch in _STRONG_LOWER:
            score += 3
        elif ch in _STRONG_OTHER:
            score += 2
        elif ch in _TYPOGRAPHIC or "─" <= ch <= "╿":  # cuadros de `tree`
            score += 1
        elif ch.isalpha():
            score += 1 if ch.islower() else 0
        else:
            score -= 2
    return score


def _pick_codepage(sample: bytes, codepages: tuple[str, ...]) -> str:
    return max(codepages, key=lambda name: _readability(sample.decode(name, "replace")))


def decode_output(data: bytes, codepages: tuple[str, ...] | None = None) -> str:
    """UTF-8 si lo es; si no, cada línea que no sea UTF-8 válido se decodifica
    con la página heredada que mejor se lee en el conjunto de esas líneas.
    Una secuencia UTF-8 cortada al final (proceso terminado a mitad de una
    escritura) no convierte en heredada una salida que por lo demás es UTF-8."""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        pass
    lines = data.split(b"\n")
    decoded: list[str | None] = []
    for line in lines:
        try:
            decoded.append(line.decode("utf-8"))
        except UnicodeDecodeError:
            decoded.append(None)
    legacy = [index for index, text in enumerate(decoded) if text is None]
    last = len(lines) - 1
    if legacy == [last]:
        try:
            lines[last].decode("utf-8")
        except UnicodeDecodeError as error:
            if error.reason == "unexpected end of data":
                decoded[last] = lines[last].decode("utf-8", "replace")
                legacy = []
    if legacy:
        sample = b"\n".join(lines[index] for index in legacy)[:SAMPLE_BYTES]
        codec = _pick_codepage(sample, codepages or legacy_codepages())
        for index in legacy:
            decoded[index] = lines[index].decode(codec, "replace")
    return "\n".join(text or "" for text in decoded)


def _invalid(message: str) -> HandsError:
    return HandsError("invalid_args", message)


def _validate_shell(shell: Any) -> str:
    if shell not in _SHELLS:
        raise _invalid("shell debe ser powershell, cmd o none")
    return shell


def _validate_command(command: Any, shell: str) -> str:
    if not isinstance(command, str) or not command.strip():
        raise _invalid("el comando está vacío")
    if len(command) > MAX_COMMAND_CHARS:
        raise _invalid("el comando es demasiado largo")
    if "\x00" in command:
        raise _invalid("el comando contiene un carácter nulo")
    if shell == "cmd" and ("\r" in command or "\n" in command):
        raise _invalid("cmd no admite comandos de varias líneas")
    return command


def _validate_cwd(cwd: Any, shell: str) -> str:
    if not isinstance(cwd, str) or not cwd.strip() or "\x00" in cwd:
        raise _invalid("la carpeta de trabajo debe ser una ruta absoluta")
    value = cwd.strip()
    unc = value.startswith(("\\\\", "//"))
    if not (re.match(r"^[A-Za-z]:[\\/]", value) or unc):
        raise _invalid("la carpeta de trabajo debe ser una ruta absoluta")
    if unc and shell == "cmd":
        raise _invalid("cmd no admite carpetas de trabajo UNC")
    return os.path.normpath(value)


def _validate_timeout(value: Any, maximum: float) -> float:
    if isinstance(value, bool):
        raise _invalid("plazo no válido")
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise _invalid("plazo no válido") from None
    if not math.isfinite(number) or number <= 0 or number > maximum:
        raise _invalid("plazo fuera de rango")
    return number


def _validate_output_cap(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise _invalid("max_output_bytes debe ser un entero")
    if not MIN_OUTPUT_BYTES <= value <= MAX_OUTPUT_BYTES:
        raise _invalid("max_output_bytes fuera de rango")
    return value


def _validate_owner(owner: Any) -> str:
    if not isinstance(owner, str) or len(owner) > 200:
        raise _invalid("owner no válido")
    return owner


def _validate_port(port: Any) -> int | None:
    if port is None:
        return None
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65_535:
        raise _invalid("puerto fuera de rango")
    return port


def validate_loopback_url(url: Any) -> str:
    """Solo http(s) hacia 127.0.0.1, ::1 o localhost, sin credenciales."""
    if not isinstance(url, str) or not url or len(url) > 2048:
        raise _invalid("URL no válida")
    if any(ch in url for ch in "\r\n\t\x00 "):
        raise _invalid("URL no válida")
    try:
        parts = urlsplit(url)
        _ = parts.port
    except ValueError:
        raise _invalid("URL no válida") from None
    if parts.scheme.lower() not in ("http", "https"):
        raise HandsError("policy_denied", "solo se comprueban URLs http(s) locales")
    host = (parts.hostname or "").lower()
    if host not in ("127.0.0.1", "::1", "localhost"):
        raise HandsError("policy_denied", "solo se comprueban direcciones locales")
    if parts.username is not None or parts.password is not None:
        raise HandsError("policy_denied", "la URL no puede llevar credenciales")
    return url


def compile_log_regex(pattern: Any) -> re.Pattern[str]:
    """Compila la expresión de disponibilidad con una gramática acotada.

    `re` no suelta el GIL mientras busca: una expresión con retroceso
    catastrófico congelaría Qt. Se rechazan cuantificadores sobre grupos,
    referencias hacia atrás, aserciones y más de dos cuantificadores sin tope
    (tres sobre 256 caracteres ya cuestan ~0,5 s). Cada línea se revisa como
    mucho una vez y truncada a 256 caracteres."""
    if not isinstance(pattern, str) or not pattern or len(pattern) > 200:
        raise _invalid("log_regex vacía o demasiado larga")
    if re.search(r"\\[1-9]|\(\?P=|\(\?<?[=!]|\\[gk]<", pattern):
        raise _invalid("log_regex no admite referencias ni aserciones")
    unbounded = 0
    prev_close = False
    i, n = 0, len(pattern)
    while i < n:
        c = pattern[i]
        if c == "\\":
            i += 2
            prev_close = False
            continue
        if c == "[":
            j = i + 1
            if j < n and pattern[j] == "^":
                j += 1
            if j < n and pattern[j] == "]":
                j += 1
            while j < n and pattern[j] != "]":
                if pattern[j] == "\\":
                    j += 1
                j += 1
            i = j + 1
            prev_close = False
            continue
        if c in "*+":
            if prev_close:
                raise _invalid("log_regex no admite cuantificadores sobre grupos")
            unbounded += 1
            i += 1
            if i < n and pattern[i] in "?+":
                i += 1
            prev_close = False
            continue
        if c == "{":
            m = re.match(r"\{(\d*)(,(\d*))?\}", pattern[i:])
            if m is not None:
                low = int(m.group(1) or 0)
                comma = m.group(2) is not None
                high = m.group(3)
                if prev_close and (comma or low > 1):
                    raise _invalid("log_regex no admite cuantificadores sobre grupos")
                if comma and (not high or int(high) > 16):
                    unbounded += 1
                i += m.end()
                prev_close = False
                continue
        prev_close = c == ")"
        i += 1
    if unbounded > 2:
        raise _invalid("log_regex tiene demasiados cuantificadores sin tope")
    try:
        return re.compile(pattern)
    except re.error:
        raise _invalid("log_regex no es una expresión válida") from None


def _decode_tail(data: bytes, truncated: bool) -> str:
    if truncated:
        skip = 0
        while skip < 3 and skip < len(data) and 0x80 <= data[skip] <= 0xBF:
            skip += 1
        data = data[skip:]
    return decode_output(data)


def _html_title(body: bytes, content_type: str) -> str:
    head = bytes(body[:262_144])
    if "html" not in content_type.lower() and b"<title" not in head[:65_536].lower():
        return ""
    charset = re.search(r"charset=\"?([\w.:-]+)", content_type, re.I)
    try:
        text = head.decode(charset.group(1) if charset else "utf-8", "replace")
    except LookupError:
        text = head.decode("utf-8", "replace")
    m = re.search(r"<title[^>]*>(.*?)</title\s*>", text, re.I | re.S)
    if m is None:
        return ""
    return " ".join(html.unescape(m.group(1)).split())[:200]


# --- Búferes de salida --------------------------------------------------------


class _TailBuffer:
    """Guarda los últimos `cap` bytes de un flujo."""

    def __init__(self, cap: int) -> None:
        self._cap = max(1, cap)
        self._buf = bytearray()
        self._lock = threading.Lock()
        self.total = 0

    def feed(self, data: bytes) -> None:
        with self._lock:
            self.total += len(data)
            self._buf += data
            extra = len(self._buf) - self._cap
            if extra > 0:
                del self._buf[:extra]

    def eof(self) -> None:
        return None

    @property
    def truncated(self) -> bool:
        return self.total > self._cap

    @property
    def size(self) -> int:
        return min(self.total, self._cap)

    def text(self) -> str:
        with self._lock:
            data = bytes(self._buf)
        return _decode_tail(data, self.truncated)


class _ServiceLog:
    """Registro circular de un servidor: líneas completas de stdout y stderr
    entrelazadas (nunca parte una línea entre los dos flujos) más la línea
    parcial en curso de cada uno."""

    def __init__(self, cap: int = LOG_RING_BYTES) -> None:
        self._cap = cap
        self._lock = threading.Lock()
        self._ring = bytearray()
        self._total = 0
        self._partials = [bytearray(), bytearray()]

    def sink(self, index: int) -> "_LogSink":
        return _LogSink(self, index)

    def _append(self, data: bytes) -> None:
        self._ring += data
        self._total += len(data)
        extra = len(self._ring) - self._cap
        if extra > 0:
            del self._ring[:extra]

    def feed(self, index: int, data: bytes) -> None:
        with self._lock:
            partial = self._partials[index]
            partial += data
            cut = partial.rfind(b"\n")
            if cut >= 0:
                self._append(bytes(partial[:cut + 1]))
                del partial[:cut + 1]
            if len(partial) > 4096:
                self._append(bytes(partial) + b"\n")
                partial.clear()

    def eof(self, index: int) -> None:
        with self._lock:
            partial = self._partials[index]
            if partial:
                self._append(bytes(partial) + b"\n")
                partial.clear()

    def snapshot(self) -> tuple[bytes, int, tuple[bytes, ...]]:
        with self._lock:
            return bytes(self._ring), self._total, tuple(bytes(p) for p in self._partials)

    def tail_text(self, max_bytes: int = LOG_TAIL_BYTES) -> str:
        ring, total, partials = self.snapshot()
        data = ring + b"".join(p + b"\n" for p in partials if p)
        truncated = total > len(ring) or len(data) > max_bytes
        return _decode_tail(data[-max_bytes:], truncated)


class _LogSink:
    def __init__(self, log: _ServiceLog, index: int) -> None:
        self._log = log
        self._index = index

    def feed(self, data: bytes) -> None:
        self._log.feed(self._index, data)

    def eof(self) -> None:
        self._log.eof(self._index)


_ANNOUNCED_URL = re.compile(r"(?i)\bhttps?://(?:localhost|127\.0\.0\.1|\[::1\]|0\.0\.0\.0|\[::\]):(\d{1,5})\b")


class _RegexWatcher:
    """Busca la expresión en las líneas nuevas del registro (cada línea una
    sola vez, truncada) más las líneas parciales en curso."""

    MAX_LINES_PER_POLL = 64
    LINE_CHARS = 256

    def __init__(self, pattern: re.Pattern[str]) -> None:
        self._rx = pattern
        self._offset = 0
        self.matched = False
        self.matched_line = ""

    def _match(self, raw: bytes) -> bool:
        text = decode_output(raw[: self.LINE_CHARS * 4])[: self.LINE_CHARS]
        if self._rx.search(text) is None:
            return False
        self.matched_line = text
        return True

    def announced_port(self) -> int | None:
        """Puerto de la URL local que anuncia la línea que coincidió (p. ej.
        «Starting development server at http://127.0.0.1:8000/»), si la hay."""
        m = _ANNOUNCED_URL.search(self.matched_line)
        if m is None:
            return None
        port = int(m.group(1))
        return port if 1 <= port <= 65_535 else None

    def check(self, log: _ServiceLog) -> bool:
        if self.matched:
            return True
        ring, total, partials = log.snapshot()
        start_abs = total - len(ring)
        begin = max(self._offset, start_abs)
        chunk = ring[begin - start_abs:]
        lines = chunk.split(b"\n")[:-1]
        consumed = 0
        checked = 0
        for line in lines:
            if checked >= self.MAX_LINES_PER_POLL:
                break
            consumed += len(line) + 1
            checked += 1
            if self._match(line):
                self.matched = True
                break
        self._offset = begin + consumed
        if not self.matched and checked < self.MAX_LINES_PER_POLL:
            self.matched = any(p and self._match(p) for p in partials)
        return self.matched


# --- Lanzamiento (en un hilo del gestor) --------------------------------------


def _system_directory() -> str:
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetSystemDirectoryW.argtypes = (wintypes.LPWSTR, wintypes.UINT)
    kernel.GetSystemDirectoryW.restype = wintypes.UINT
    buffer = ctypes.create_unicode_buffer(520)
    length = kernel.GetSystemDirectoryW(buffer, len(buffer))
    if not length or length >= len(buffer):
        raise HandsError("process_failed", "no se encontró el directorio del sistema")
    return buffer.value


def _env_lookup(env: Mapping[str, str], name: str) -> str:
    for key, value in env.items():
        if key.upper() == name:
            return value
    return ""


def _runnable(path: str) -> str:
    if os.path.splitext(path)[1].lower() not in _RUNNABLE_EXTS:
        raise _invalid("sin shell solo se ejecutan programas .exe; un script necesita shell cmd o powershell")
    return path


def resolve_executable(name: str, cwd: str, env: Mapping[str, str]) -> str:
    """Resuelve argv[0] para `shell="none"` sin buscar en el directorio actual
    de Shoko: una ruta se toma relativa a `cwd`; un nombre, con el PATH del
    hijo (solo entradas absolutas) y su PATHEXT."""
    if not name or "\x00" in name:
        raise _invalid("programa vacío")
    if any(sep in name for sep in "\\/") or re.match(r"^[A-Za-z]:", name):
        base = name if re.match(r"^(?:[A-Za-z]:[\\/]|\\\\|//)", name) else os.path.join(cwd, name)
        candidates = [base] if os.path.splitext(base)[1] else [base + ".exe", base + ".com"]
        for candidate in candidates:
            if os.path.isfile(candidate):
                return _runnable(candidate)
        raise HandsError("not_found", "no se encontró el programa")
    exts = [e.lower() for e in (_env_lookup(env, "PATHEXT") or ".COM;.EXE;.BAT;.CMD").split(";") if e]
    given = os.path.splitext(name)[1].lower()
    for directory in _env_lookup(env, "PATH").split(os.pathsep):
        directory = directory.strip().strip('"')
        if not directory or not re.match(r"^(?:[A-Za-z]:[\\/]|\\\\)", directory):
            continue
        tries = [name] if given in exts else []
        tries += [name + ext for ext in exts]
        for candidate_name in tries:
            candidate = os.path.join(directory, candidate_name)
            if os.path.isfile(candidate):
                return _runnable(candidate)
    raise HandsError("not_found", "no se encontró el programa")


@dataclass(frozen=True, repr=False)
class _LaunchPlan:
    executable: str
    command_line: str
    cwd: str
    env: dict[str, str]

    def __repr__(self) -> str:
        return "_LaunchPlan()"


def build_launch_plan(command: str, shell: str, cwd: str, env: dict[str, str]) -> _LaunchPlan:
    """Arma ejecutable y línea de comando exacta (bloquea: toca disco)."""
    if not os.path.isdir(cwd):
        raise _invalid("la carpeta de trabajo no existe")
    system = _system_directory()
    if shell == "powershell":
        executable = os.path.join(system, "WindowsPowerShell", "v1.0", "powershell.exe")
        line = subprocess.list2cmdline(["powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive",
                                        "-Command", command])
    elif shell == "cmd":
        executable = os.path.join(system, "cmd.exe")
        line = 'cmd.exe /d /s /c "' + command + '"'
    else:
        argv = split_windows_argv(command)
        if not argv or not argv[0]:
            raise _invalid("falta el programa")
        executable = resolve_executable(argv[0], cwd, env)
        line = subprocess.list2cmdline(argv)
    if not os.path.isfile(executable):
        raise HandsError("not_found", "no se encontró el intérprete")
    if len(line) > MAX_COMMAND_LINE:
        raise _invalid("la línea de comando es demasiado larga")
    return _LaunchPlan(executable, line, cwd, env)


@dataclass(repr=False)
class _Spawned:
    popen: subprocess.Popen
    job: Any
    pid: int
    tree: Any = None  # jobs.ProcessTree (None solo en dobles de prueba)


def _close_pipes(popen: subprocess.Popen) -> None:
    for stream in (popen.stdout, popen.stderr):
        if stream is not None:
            with contextlib.suppress(Exception):
                stream.close()


def _discard(spawned: _Spawned) -> None:
    """Termina y suelta un lanzamiento que nadie va a gestionar."""
    with contextlib.suppress(Exception):
        if spawned.tree is not None:
            for handle in spawned.tree.kill(1):
                jobs.close_handle(handle)
        else:
            spawned.job.terminate(1)
    with contextlib.suppress(Exception):
        spawned.job.close()
    if spawned.tree is not None:
        with contextlib.suppress(Exception):
            spawned.tree.close()
    _close_pipes(spawned.popen)


def _spawn(command: str, shell: str, cwd: str, env: dict[str, str]) -> _Spawned:
    """Crea el proceso suspendido, lo mete en un Job nuevo y lo reanuda."""
    plan = build_launch_plan(command, shell, cwd, env)
    job = jobs.Job(kill_on_close=True)
    try:
        popen = subprocess.Popen(plan.command_line, executable=plan.executable, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=plan.cwd, env=plan.env,
                                 creationflags=_CREATION_FLAGS, bufsize=0, close_fds=True)
    except OSError as error:
        job.close()
        raise HandsError("process_failed", "no se pudo crear el proceso",
                         detail={"winerror": getattr(error, "winerror", None)}) from None
    except BaseException:
        job.close()
        raise
    handle = None
    tree = None
    try:
        handle = jobs.open_process(popen.pid)
        job.assign(handle)
        # El árbol se rastrea desde antes de reanudar: nada de lo que cree el
        # proceso (tampoco lo que escape del Job) se le pasa por alto.
        tree = jobs.ProcessTree(job, popen.pid)
        jobs.resume_process(handle)
    except BaseException as error:
        # Suspendido: nunca llegó a ejecutarse.
        with contextlib.suppress(Exception):
            popen.kill()
        with contextlib.suppress(Exception):
            popen.wait(timeout=5)
        _close_pipes(popen)
        if tree is not None:
            tree.close()
        job.close()
        if isinstance(error, HandsError):
            raise HandsError(error.code, "el proceso no llegó a ejecutarse", detail=error.detail) from None
        raise
    finally:
        if handle:
            jobs.close_handle(handle)
    return _Spawned(popen, job, popen.pid, tree)


def _discard_spawn(future: "asyncio.Future[_Spawned]") -> None:
    if future.cancelled() or future.exception() is not None:
        return
    _discard(future.result())


def _deliver(loop: asyncio.AbstractEventLoop, future: asyncio.Future, value: Any) -> None:
    def _set() -> None:
        if not future.done():
            future.set_result(value)

    try:
        loop.call_soon_threadsafe(_set)
    except RuntimeError:
        pass  # el bucle ya se cerró


class _Managed:
    """Un proceso lanzado: Job, hilos lectores y un hilo que espera la salida."""

    def __init__(self, spawned: _Spawned, loop: asyncio.AbstractEventLoop, sinks: tuple[Any, Any],
                 started: float, secrets_: tuple[str, ...] = ()) -> None:
        self.popen = spawned.popen
        self.job = spawned.job
        self.tree = spawned.tree
        self.pid = spawned.pid
        self.started = started
        self.secrets = secrets_  # valores a redactar de su salida
        self.killed_by: str | None = None
        self.exited: asyncio.Future = loop.create_future()
        self.readers_done: asyncio.Future = loop.create_future()
        self._loop = loop
        self._pending = 2
        self._lock = threading.Lock()
        for name, stream, sink in (("out", self.popen.stdout, sinks[0]), ("err", self.popen.stderr, sinks[1])):
            threading.Thread(target=self._read, args=(stream, sink), daemon=True,
                             name=f"shoko-terminal-{name}-{self.pid}").start()
        threading.Thread(target=self._wait, daemon=True, name=f"shoko-terminal-wait-{self.pid}").start()

    def _read(self, stream: Any, sink: Any) -> None:
        try:
            while True:
                try:
                    chunk = stream.read(65_536)
                except (OSError, ValueError):
                    break
                if not chunk:
                    break
                sink.feed(chunk)
        finally:
            with contextlib.suppress(Exception):
                stream.close()
            with contextlib.suppress(Exception):
                sink.eof()
            with self._lock:
                self._pending -= 1
                last = self._pending == 0
            if last:
                _deliver(self._loop, self.readers_done, None)

    def _wait(self) -> None:
        try:
            code = self.popen.wait()
        except Exception:  # noqa: BLE001
            code = None
        _deliver(self._loop, self.exited, code)

    def main_alive(self) -> bool:
        return self.popen.poll() is None

    def active(self) -> int:
        """Procesos vivos del árbol (Job + escapados rastreados); -1 si no se
        pudo consultar el Job."""
        if self.job.closed:
            return 0
        try:
            count = self.job.active_processes()
        except HandsError:
            return -1
        if self.tree is not None:
            count += self.tree.escaped_alive()
        return count

    def refresh_tree(self) -> None:
        """Rastrea descendientes nuevos (también los que escaparon del Job).
        Bloquea unos ms: desde un hilo."""
        if self.tree is not None:
            self.tree.refresh()

    @property
    def port_source(self) -> Any:
        """Quien sabe los pids del árbol: el ProcessTree (Job + escapados)."""
        return self.tree if self.tree is not None else self.job

    def kill_now(self, reason: str | None) -> list[int]:
        """Sincrónico e inmediato: rastrea el árbol, toma los HANDLEs de sus
        procesos y lo termina: el Job entero y cada descendiente que escapó
        del Job (en ese orden: tras terminar, la lista del Job se vacía antes
        de que los procesos estén señalados). Devuelve los HANDLEs para
        verificar la salida con `jobs.wait_handles`."""
        if reason is not None and self.killed_by is None and (self.main_alive() or self.active() > 0):
            self.killed_by = reason
        if self.tree is not None and not self.tree.closed:
            try:
                return self.tree.kill(1)
            except HandsError:
                pass  # sin árbol: al menos el Job
        handles: list[int] = []
        if not self.job.closed:
            with contextlib.suppress(HandsError):
                handles = self.job.member_handles()
        with contextlib.suppress(HandsError):
            self.job.terminate(1)
        return handles

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self.job.close()
        if self.tree is not None:
            with contextlib.suppress(Exception):
                self.tree.close()  # último recurso para lo que escapó del Job


def _result_texts(out: _TailBuffer, err: _TailBuffer, secrets_: tuple[str, ...]) -> tuple[str, str]:
    return redact_known(out.text(), secrets_), redact_known(err.text(), secrets_)


async def _wait_future(future: asyncio.Future, timeout: float) -> bool:
    if future.done():
        return True
    try:
        await asyncio.wait_for(asyncio.shield(future), timeout)
        return True
    except TimeoutError:
        return False


# --- Puertos de escucha (propiedad del puerto) ---------------------------------

_V4_LOOPBACK = frozenset({"127.0.0.1", "0.0.0.0"})
_V6_DUAL = frozenset({"::", "::ffff:127.0.0.1"})
_V6_LOOPBACK = frozenset({"::1", "::"})


def _families_for(host: str) -> tuple[frozenset[str] | None, frozenset[str] | None]:
    """Direcciones locales de escucha que atenderían una conexión a `host`."""
    if host == "::1":
        return None, _V6_LOOPBACK
    if host == "localhost":
        return _V4_LOOPBACK, _V6_LOOPBACK | _V6_DUAL
    return _V4_LOOPBACK, _V6_DUAL


def _listener_table() -> list[tuple[int, str, int, int]] | None:
    """Todos los sockets TCP en escucha de la máquina (IPv4 e IPv6) como
    (familia, dirección local, puerto, pid). None si la tabla no se pudo
    leer (quien llama falla cerrado). Bloquea: llámese desde un hilo."""
    try:
        import ctypes
        from ctypes import wintypes

        iphlp = ctypes.WinDLL("iphlpapi", use_last_error=True)
    except (OSError, AttributeError):  # fuera de Windows
        return None
    fn = iphlp.GetExtendedTcpTable
    fn.argtypes = (ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD), wintypes.BOOL, wintypes.ULONG,
                   ctypes.c_int, wintypes.ULONG)
    fn.restype = wintypes.DWORD
    rows: list[tuple[int, str, int, int]] = []
    for family, row_size in ((socket.AF_INET, 24), (23, 56)):
        size = wintypes.DWORD(0)
        buffer = None
        for _ in range(6):
            result = fn(buffer, ctypes.byref(size), False, family, 3, 0)  # TCP_TABLE_OWNER_PID_LISTENER
            if result == 0 and buffer is not None:
                break
            if result in (0, 122):  # 122 = ERROR_INSUFFICIENT_BUFFER
                buffer = ctypes.create_string_buffer(max(int(size.value), 4) + 4096)
                size = wintypes.DWORD(len(buffer))
                continue
            if family != socket.AF_INET and result in (50, 87):  # sin pila IPv6: no hay filas IPv6
                break
            return None
        else:
            return None
        if buffer is None or result != 0:
            continue
        raw = buffer.raw
        count = struct.unpack_from("<I", raw, 0)[0]
        if 4 + count * row_size > len(raw):
            return None
        for index in range(count):
            base = 4 + index * row_size
            if family == socket.AF_INET:
                _state, laddr, lport, _raddr, _rport, pid = struct.unpack_from("<6I", raw, base)
                address = socket.inet_ntoa(struct.pack("<I", laddr))
            else:
                address = socket.inet_ntop(socket.AF_INET6, raw[base:base + 16])
                lport = struct.unpack_from("<I", raw, base + 20)[0]
                pid = struct.unpack_from("<I", raw, base + 52)[0]
            rows.append((family, address, socket.ntohs(lport & 0xFFFF), int(pid)))
    return rows


def tcp_listeners(port: int, v4: frozenset[str] | None, v6: frozenset[str] | None) -> set[int] | None:
    """Pids que escuchan en `port` en alguna de esas direcciones. None si la
    tabla de TCP no se pudo leer (quien llama falla cerrado)."""
    rows = _listener_table()
    if rows is None:
        return None
    owners: set[int] = set()
    for family, address, local_port, pid in rows:
        addresses = v4 if family == socket.AF_INET else v6
        if addresses is not None and local_port == port and address in addresses:
            owners.add(pid)
    return owners


def _refresh(source: Any) -> None:
    refresh = getattr(source, "refresh", None)
    if refresh is not None:
        with contextlib.suppress(HandsError):
            refresh()


def job_listening_ports(source: Any) -> tuple[tuple[int, ...], bool]:
    """Puertos TCP en escucha (cualquier dirección, IPv4 o IPv6) de los
    procesos del árbol de un servicio: `(puertos, observado)`. `source` es
    su `jobs.ProcessTree` (miembros del Job más descendientes que escaparon
    de él, p. ej. el Python real detrás de un alias de WindowsApps) o, en su
    defecto, el Job. `observado=False` si no se pudo leer el árbol o la
    tabla de TCP. Un pid cuenta solo si sigue en el árbol después de leer la
    tabla (un pid reutilizado entre las dos lecturas no se atribuye). Bloquea."""
    if source.closed:
        return (), True  # cerrado = sin procesos
    _refresh(source)
    try:
        before = set(source.pids())
    except HandsError:
        return (), False
    if not before:
        return (), True
    rows = _listener_table()
    if rows is None:
        return (), False
    try:
        members = before & set(source.pids())
    except HandsError:
        return (), False
    return tuple(sorted({port for _family, _address, port, pid in rows if pid in members})), True


def _ports_of_jobs(sources: list[Any]) -> list[tuple[tuple[int, ...], bool]]:
    return [job_listening_ports(source) for source in sources]


def _ownership(port: int, host: str, source: Any) -> tuple[set[int] | None, set[int]]:
    v4, v6 = _families_for(host)
    _refresh(source)
    owners = tcp_listeners(port, v4, v6)
    try:
        pids = set(source.pids())
    except HandsError:
        pids = set()
    return owners, pids


async def _loopback_get(url: str, timeout: float, max_body: int) -> dict[str, Any]:
    url = validate_loopback_url(url)
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    port = parts.port or (443 if parts.scheme.lower() == "https" else 80)
    if host == "localhost":
        loop = asyncio.get_running_loop()
        try:
            infos = await asyncio.wait_for(loop.getaddrinfo("localhost", port, type=socket.SOCK_STREAM), timeout)
        except (OSError, TimeoutError):
            raise HandsError("io_error", "no se pudo resolver localhost", detail={"kind": "resolve"}) from None
        addresses = [info[4][0].split("%", 1)[0] for info in infos]
        if not addresses or not all(ipaddress.ip_address(a).is_loopback for a in addresses):
            raise HandsError("policy_denied", "localhost no resuelve a una dirección local")
    started = time.perf_counter()
    body = bytearray()
    truncated = False
    try:
        async with asyncio.timeout(timeout):
            # verify=False: el destino ya se comprobó que es esta máquina (un
            # servidor de desarrollo https suele tener certificado propio), y
            # así no se carga el almacén de certificados en el hilo de Qt.
            # Cuerpo sin descomprimir (identity + aiter_raw): el tope de bytes
            # es real aunque el servidor mande una bomba gzip.
            async with httpx.AsyncClient(trust_env=False, follow_redirects=False, verify=False,
                                         timeout=httpx.Timeout(timeout)) as client:
                async with client.stream("GET", url, headers={"User-Agent": "Shoko-Manos/1", "Accept": "*/*",
                                                              "Accept-Encoding": "identity"}) as response:
                    async for chunk in response.aiter_raw():
                        room = max_body - len(body)
                        if len(chunk) > room:
                            body += chunk[:room]
                            truncated = True
                            break
                        body += chunk
                    status = response.status_code
                    content_type = response.headers.get("content-type", "")
                    content_encoding = response.headers.get("content-encoding", "").strip().lower()
    except (TimeoutError, httpx.TimeoutException):
        raise HandsError("timeout", "el servidor local no respondió a tiempo") from None
    except httpx.ConnectError:
        raise HandsError("io_error", "no se pudo conectar con el servidor local", detail={"kind": "connect"}) from None
    except httpx.HTTPError:
        raise HandsError("io_error", "falló la petición al servidor local", detail={"kind": "http"}) from None
    elapsed_ms = int((time.perf_counter() - started) * 1000)
    title = "" if content_encoding not in ("", "identity") else _html_title(bytes(body), content_type)
    return {"status": int(status), "content_type": content_type[:120], "bytes": len(body),
            "title": title, "elapsed_ms": elapsed_ms, "truncated": truncated}


# --- Gestor -----------------------------------------------------------------


@dataclass(eq=False, repr=False)
class _RunningCommand:
    owner: str
    managed: _Managed


class _Service:
    def __init__(self, service_id: str, owner: str, label: str, managed: _Managed, log: _ServiceLog,
                 port: int | None, url: str | None) -> None:
        self.service_id = service_id
        self.owner = owner
        self.label = label
        self.managed = managed
        self.log = log
        self.port = port
        self.url = url
        self.ready = False
        self.stopped = False
        self.finished_at: float | None = None

    def alive(self) -> bool:
        active = self.managed.active()
        if active < 0:
            return self.managed.main_alive()
        return active > 0

    def info(self, ports: tuple[tuple[int, ...], bool] = ((), False)) -> ServiceInfo:
        """`ports`: (puertos en escucha del Job, observado), leídos en un hilo
        justo antes (ver `ProcessManager._infos`)."""
        running = self.alive()
        exit_code = None
        listening, observed = ports
        if not running:
            if self.finished_at is None:
                self.finished_at = time.monotonic()
            if not self.managed.job.closed:
                self.managed.close()  # sin procesos vivos: cerrar no mata nada
            if self.managed.killed_by is None:
                exit_code = self.managed.popen.poll()
            listening, observed = (), True  # sin procesos no hay puertos
        return ServiceInfo(service_id=self.service_id, pid=self.managed.pid, running=running,
                           ready=self.ready and running, port=self.port, url=self.url,
                           log_tail=redact_known(self.log.tail_text(), self.managed.secrets),
                           exit_code=exit_code, label=self.label,
                           listening_ports=tuple(listening), ports_observed=bool(observed))

    def __repr__(self) -> str:
        return f"_Service(id={self.service_id!r})"


class ProcessManager:
    """Terminal de Manos (ver el docstring del módulo).

    `known_secrets` (opcional): secretos de Shoko que no viven en variables
    de entorno (clave maestra, clave del proveedor…) y que se redactan de
    toda salida, además de los valores de las variables con forma de
    secreto."""

    def __init__(self, *, known_secrets: Iterable[str] = ()) -> None:
        self._known_secrets = _clean_secrets(known_secrets)
        self._commands: dict[int, _RunningCommand] = {}
        self._services: dict[str, _Service] = {}
        self._pending_services = 0
        self._closed = False
        self._pool: ThreadPoolExecutor | None = None
        self._seq = itertools.count(1)
        # stop_owned(owner) incrementa esto: un lanzamiento que estaba en curso
        # para ese owner se termina en cuanto el proceso existe.
        self._stop_generation: dict[str, int] = {}

    def __repr__(self) -> str:
        return f"ProcessManager(commands={len(self._commands)}, services={len(self._services)}, closed={self._closed})"

    # --- internos ---------------------------------------------------------
    @staticmethod
    def _require_platform() -> None:
        if _PLATFORM != "nt":
            raise HandsError("unavailable_platform", "el gestor de procesos solo funciona en Windows")

    def _require_open(self) -> None:
        if self._closed:
            raise HandsError("stopped", "el gestor de procesos está cerrado")

    def _executor(self) -> ThreadPoolExecutor:
        if self._pool is None:
            self._pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="shoko-terminal")
        return self._pool

    async def _launch(self, command: str, shell: str, cwd: str, sinks: tuple[Any, Any]) -> _Managed:
        loop = asyncio.get_running_loop()
        env = child_environment()
        hidden = _clean_secrets(secret_env_values() + self._known_secrets)
        started = time.monotonic()
        future = loop.run_in_executor(self._executor(), _spawn, command, shell, cwd, env)
        try:
            spawned = await asyncio.shield(future)
        except asyncio.CancelledError:
            future.add_done_callback(_discard_spawn)
            raise
        if self._closed:
            _discard(spawned)
            raise HandsError("stopped", "el gestor de procesos se cerró", attempted=True)
        return _Managed(spawned, loop, sinks, started, hidden)

    def _begin_kill(self, managed: _Managed, reason: str | None) -> "asyncio.Future[bool]":
        """Sincrónico, sin esperas: termina el árbol YA y deja en un hilo la
        espera de cada proceso. Ese hilo cierra los HANDLEs aunque quien
        llama sea cancelado antes de mirar el resultado."""
        loop = asyncio.get_running_loop()
        handles = managed.kill_now(reason)
        try:
            return loop.run_in_executor(self._executor(), jobs.wait_handles, handles, STOP_WAIT_S)
        except RuntimeError:  # sin hilos disponibles: no se puede comprobar
            for handle in handles:
                with contextlib.suppress(Exception):
                    jobs.close_handle(handle)
            failed: asyncio.Future[bool] = loop.create_future()
            failed.set_result(False)
            return failed

    @staticmethod
    async def _verify_exit(managed: _Managed, waiting: "asyncio.Future[bool]") -> bool:
        """True solo si todos los procesos salieron y el Job quedó vacío."""
        try:
            exited = bool(await asyncio.wait_for(asyncio.shield(waiting), STOP_WAIT_S + 2.0))
        except (HandsError, TimeoutError):
            exited = False
        return exited and managed.active() == 0

    async def _infos(self, services: list[_Service]) -> list[ServiceInfo]:
        """ServiceInfo con los puertos en escucha de cada Job, leídos en un
        hilo (la tabla de TCP de la máquina no se lee en el hilo de Qt)."""
        open_services = [svc for svc in services if not svc.managed.job.closed]
        ports: list[tuple[tuple[int, ...], bool]] = []
        if open_services:
            loop = asyncio.get_running_loop()
            try:
                ports = await loop.run_in_executor(self._executor(), _ports_of_jobs,
                                                   [svc.managed.port_source for svc in open_services])
            except (RuntimeError, HandsError):
                ports = [((), False)] * len(open_services)
        by_service = dict(zip((svc.service_id for svc in open_services), ports))
        return [svc.info(by_service.get(svc.service_id, ((), True))) for svc in services]

    async def _info(self, service: _Service) -> ServiceInfo:
        return (await self._infos([service]))[0]

    async def _job_listens(self, port: int, managed: _Managed) -> bool:
        loop = asyncio.get_running_loop()
        try:
            listening, observed = await loop.run_in_executor(self._executor(), job_listening_ports,
                                                             managed.port_source)
        except Exception:  # noqa: BLE001 - sin tabla: falla cerrado
            return False
        return observed and port in listening

    async def _kill_tree(self, managed: _Managed, reason: str | None) -> bool:
        """Termina el árbol ya y verifica que cada proceso haya salido."""
        return await self._verify_exit(managed, self._begin_kill(managed, reason))

    async def _reap_leftovers(self, managed: _Managed) -> None:
        """Tras salir el proceso principal: termina lo que quede (nietos,
        también los que escaparon del Job) y espera las tuberías."""
        if managed.tree is not None:
            loop = asyncio.get_running_loop()
            with contextlib.suppress(RuntimeError, HandsError):
                await loop.run_in_executor(self._executor(), managed.refresh_tree)
        if managed.active() != 0 and not await self._kill_tree(managed, None):
            logger.warning("Manos: no se comprobó el cierre de los procesos restantes de un comando")
        if not await _wait_future(managed.readers_done, READERS_WAIT_S):
            logger.warning("Manos: las tuberías de salida no se cerraron a tiempo")

    # --- TerminalPort -----------------------------------------------------
    async def run(self, command: str, *, cwd: str, timeout_s: float,
                  shell: ShellName = "powershell", max_output_bytes: int = 262_144,
                  owner: str = "") -> CommandResult:
        self._require_platform()
        self._require_open()
        shell = _validate_shell(shell)
        command = _validate_command(command, shell)
        cwd = _validate_cwd(cwd, shell)
        timeout = _validate_timeout(timeout_s, MAX_RUN_TIMEOUT_S)
        cap = _validate_output_cap(max_output_bytes)
        owner = _validate_owner(owner)
        half = max(1, cap // 2)
        out, err = _TailBuffer(half), _TailBuffer(half)
        generation = self._stop_generation.get(owner, 0)
        managed = await self._launch(command, shell, cwd, (out, err))
        key = next(self._seq)
        self._commands[key] = _RunningCommand(owner, managed)
        timed_out = False
        try:
            if self._stop_generation.get(owner, 0) != generation:
                await self._kill_tree(managed, "stop")  # stop_owned llegó durante el lanzamiento
            try:
                await asyncio.wait_for(asyncio.shield(managed.exited), timeout)
            except TimeoutError:
                timed_out = True
                if not await self._kill_tree(managed, "timeout"):
                    logger.warning("Manos: no se comprobó el cierre de un comando vencido")
                await _wait_future(managed.exited, STOP_WAIT_S)
            await self._reap_leftovers(managed)
        except asyncio.CancelledError:
            waiting = self._begin_kill(managed, "cancel")  # inmediato, antes de cualquier espera
            with contextlib.suppress(asyncio.CancelledError):
                await self._verify_exit(managed, waiting)
            raise
        finally:
            self._commands.pop(key, None)
            if managed.active() > 0:
                logger.warning("Manos: quedaron procesos en el Job al cerrar un comando")
            managed.close()
        killed = managed.killed_by
        exit_code = None if killed else managed.popen.poll()
        duration = round(time.monotonic() - managed.started, 3)
        if out.size + err.size > INLINE_DECODE_BYTES:  # decodificar megas no congela Qt
            stdout, stderr = await asyncio.to_thread(_result_texts, out, err, managed.secrets)
        else:
            stdout, stderr = _result_texts(out, err, managed.secrets)
        return CommandResult(
            exit_code=exit_code,
            timed_out=timed_out,
            cancelled=killed in ("stop", "close"),
            duration_s=duration,
            stdout_tail=stdout,
            stderr_tail=stderr,
            truncated=out.truncated or err.truncated,
            pid=managed.pid,
        )

    async def start_service(self, command: str, *, cwd: str, ready: ReadySpec, timeout_s: float,
                            shell: ShellName = "powershell", owner: str = "", label: str = "") -> ServiceInfo:
        self._require_platform()
        self._require_open()
        shell = _validate_shell(shell)
        command = _validate_command(command, shell)
        cwd = _validate_cwd(cwd, shell)
        timeout = _validate_timeout(timeout_s, MAX_SERVICE_TIMEOUT_S)
        owner = _validate_owner(owner)
        label = label[:120] if isinstance(label, str) else ""
        if not isinstance(ready, ReadySpec):
            raise _invalid("ready debe ser un ReadySpec")
        port = _validate_port(ready.port)
        url = validate_loopback_url(ready.url) if ready.url is not None else None
        pattern = compile_log_regex(ready.log_regex) if ready.log_regex is not None else None
        for svc in list(self._services.values()):
            if not svc.managed.job.closed and not svc.alive():
                svc.managed.close()  # murió solo: suelta su Job y su árbol (no queda nada que matar)
                if svc.finished_at is None:
                    svc.finished_at = time.monotonic()
        live = sum(1 for svc in self._services.values() if not svc.stopped and svc.alive())
        if live + self._pending_services >= MAX_SERVICES:
            raise _invalid("ya hay 4 servidores en marcha")
        loop = asyncio.get_running_loop()
        generation = self._stop_generation.get(owner, 0)
        self._pending_services += 1
        try:
            for check_port, host in self._ports_of(port, url):
                owners = await loop.run_in_executor(self._executor(), tcp_listeners, check_port,
                                                    *_families_for(host))
                if owners:
                    raise HandsError("collision", "otro proceso ya escucha en ese puerto",
                                     detail={"port": check_port})
            log = _ServiceLog(LOG_RING_BYTES)
            managed = await self._launch(command, shell, cwd, (log.sink(0), log.sink(1)))
        finally:
            self._pending_services -= 1
        service = _Service("svc-" + secrets.token_hex(6), owner, label, managed, log, port, url)
        self._services[service.service_id] = service
        self._prune_services()
        if self._stop_generation.get(owner, 0) != generation:
            await self._stop(service, "stop")  # stop_owned llegó durante el lanzamiento
            return await self._info(service)
        try:
            service.ready = await self._wait_ready(service, port, url, pattern, timeout)
            return await self._info(service)
        except asyncio.CancelledError:
            waiting = self._begin_kill(managed, "cancel")
            with contextlib.suppress(asyncio.CancelledError):
                await self._verify_exit(managed, waiting)
            service.stopped = True
            managed.close()
            raise

    @staticmethod
    def _ports_of(port: int | None, url: str | None) -> list[tuple[int, str]]:
        out: list[tuple[int, str]] = []
        if port is not None:
            # Un puerto sin host es «esta máquina»: 127.0.0.1 o ::1 (Node 17+
            # escucha solo en ::1 cuando el servidor pide «localhost»).
            out.append((port, "localhost"))
        if url is not None:
            parts = urlsplit(url)
            url_port = parts.port or (443 if parts.scheme.lower() == "https" else 80)
            host = (parts.hostname or "").lower()
            if (url_port, host) not in out:
                out.append((url_port, host))
        return out

    async def _owned_listener(self, port: int, host: str, managed: _Managed) -> bool:
        loop = asyncio.get_running_loop()
        try:
            owners, pids = await loop.run_in_executor(self._executor(), _ownership, port, host,
                                                      managed.port_source)
        except Exception:  # noqa: BLE001 - tabla ilegible: falla cerrado
            return False
        return bool(owners) and owners is not None and owners <= pids

    async def _port_ready(self, port: int, managed: _Managed) -> bool:
        if not await self._owned_listener(port, "localhost", managed):
            return False
        for host in ("127.0.0.1", "::1"):
            try:
                _reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), 1.0)
            except (OSError, TimeoutError):
                continue
            writer.close()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(writer.wait_closed(), 1.0)
            return True
        return False

    async def _url_ready(self, url: str, managed: _Managed) -> bool:
        parts = urlsplit(url)
        port = parts.port or (443 if parts.scheme.lower() == "https" else 80)
        if not await self._owned_listener(port, (parts.hostname or "").lower(), managed):
            return False
        try:
            result = await _loopback_get(url, 2.0, 65_536)
        except HandsError:
            return False
        return result["status"] < 500

    async def _wait_ready(self, service: _Service, port: int | None, url: str | None,
                          pattern: re.Pattern[str] | None, timeout: float) -> bool:
        managed = service.managed
        deadline = time.monotonic() + timeout
        watcher = _RegexWatcher(pattern) if pattern is not None else None
        while True:
            if not service.alive():
                await _wait_future(managed.readers_done, 2.0)
                return False
            ok = True
            if port is not None:
                ok = await self._port_ready(port, managed)
            if ok and url is not None:
                ok = await self._url_ready(url, managed)
            if ok and watcher is not None:
                ok = watcher.check(service.log)
                announced = watcher.announced_port() if ok else None
                if announced is not None:
                    # La línea anuncia una URL local: listo solo cuando el Job
                    # escucha de verdad en ese puerto (Django anuncia la URL
                    # ANTES de intentar abrir el puerto, y otro servidor que ya
                    # lo tuviera respondería por él).
                    ok = await self._job_listens(announced, managed)
            if port is None and url is None and watcher is None:
                ok = time.monotonic() - managed.started >= ALIVE_READY_S
            if ok and service.alive():
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            await asyncio.sleep(min(READY_POLL_S, remaining))

    def _prune_services(self) -> None:
        finished = [svc for svc in self._services.values() if svc.stopped or svc.managed.job.closed]
        excess = len(finished) - MAX_FINISHED_SERVICES
        for svc in finished[:max(0, excess)]:
            self._services.pop(svc.service_id, None)

    def _get_service(self, service_id: Any) -> _Service:
        service = self._services.get(service_id) if isinstance(service_id, str) else None
        if service is None:
            raise HandsError("not_found", "no hay un servidor con ese identificador")
        return service

    async def service(self, service_id: str) -> ServiceInfo:
        self._require_platform()
        return await self._info(self._get_service(service_id))

    async def services(self, owner: str | None = None) -> tuple[ServiceInfo, ...]:
        self._require_platform()
        chosen = [svc for svc in list(self._services.values()) if owner is None or svc.owner == owner]
        return tuple(await self._infos(chosen))

    async def _stop(self, service: _Service, reason: str,
                    waiting: "asyncio.Future[bool] | None" = None) -> bool:
        """`waiting`: la espera de una terminación ya empezada con `_begin_kill`."""
        managed = service.managed
        if not managed.job.closed:
            if waiting is None:
                waiting = self._begin_kill(managed, reason)
            verified = await self._verify_exit(managed, waiting)
            await _wait_future(managed.exited, STOP_WAIT_S)
            await _wait_future(managed.readers_done, 2.0)
            if not verified or managed.active() != 0:
                return False  # sin verificar: el Job sigue abierto para reintentar
            managed.close()
        service.stopped = True
        service.ready = False
        if service.finished_at is None:
            service.finished_at = time.monotonic()
        return True

    async def stop_service(self, service_id: str) -> bool:
        self._require_platform()
        return await self._stop(self._get_service(service_id), "stop")

    async def stop_owned(self, owner: str) -> int:
        self._require_platform()
        owner = _validate_owner(owner)
        self._stop_generation[owner] = self._stop_generation.get(owner, 0) + 1
        commands = [rc for rc in list(self._commands.values()) if rc.owner == owner]
        services = [svc for svc in list(self._services.values())
                    if svc.owner == owner and not svc.managed.job.closed]
        # Todos se terminan ya, antes del primer `await` (una cancelación de
        # quien llama no deja nada vivo); después se verifica cada uno.
        killed = [(rc.managed, self._begin_kill(rc.managed, "stop")) for rc in commands]
        stopping = [(svc, self._begin_kill(svc.managed, "stop")) for svc in services]
        results = await asyncio.gather(
            *(self._verify_exit(managed, waiting) for managed, waiting in killed),
            *(self._stop(svc, "stop", waiting) for svc, waiting in stopping),
            return_exceptions=True,
        )
        return sum(1 for result in results if result is True)

    async def http_check(self, url: str, *, timeout_s: float = 10.0) -> dict[str, Any]:
        self._require_platform()
        url = validate_loopback_url(url)
        timeout = _validate_timeout(timeout_s, MAX_HTTP_TIMEOUT_S)
        return await _loopback_get(url, timeout, HTTP_BODY_CAP)

    async def close(self) -> None:
        """Termina todo lo que el gestor lanzó. Idempotente."""
        if _PLATFORM != "nt" or self._closed:
            return
        self._closed = True
        commands = list(self._commands.values())
        services = [svc for svc in self._services.values() if not svc.managed.job.closed]
        killed = [(rc.managed, self._begin_kill(rc.managed, "close")) for rc in commands]
        stopping = [(svc, self._begin_kill(svc.managed, "close")) for svc in services]
        results = await asyncio.gather(
            *(self._verify_exit(managed, waiting) for managed, waiting in killed),
            *(self._stop(svc, "close", waiting) for svc, waiting in stopping),
            return_exceptions=True,
        )
        if not all(result is True for result in results):
            logger.warning("Manos: al cerrar no se comprobó el fin de todos los procesos")
        for svc in self._services.values():
            svc.managed.close()  # último recurso: kill-on-close
        pool, self._pool = self._pool, None
        if pool is not None:
            pool.shutdown(wait=False, cancel_futures=True)


__all__ = [
    "ProcessManager", "build_launch_plan", "child_environment", "compile_log_regex", "decode_output",
    "job_listening_ports", "legacy_codepages", "redact_known", "resolve_executable", "secret_env_values",
    "tcp_listeners", "validate_loopback_url",
]
