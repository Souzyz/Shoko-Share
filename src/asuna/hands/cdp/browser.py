"""Navegador de Shoko por Chrome DevTools Protocol: perfil dedicado, solo loopback.

Modelo de sesión (definición explícita pedida por el usuario)
======================================================

1. **Proceso propio.** Shoko solo maneja un navegador que ella misma lanzó con
   `--user-data-dir=<profile_dir>` (un perfil DEDICADO de Shoko, nunca un
   perfil del usuario), `--remote-debugging-port=0` (el puerto real se lee del
   archivo `DevToolsActivePort` DENTRO de ese perfil; el endpoint escucha solo
   en loopback), `--no-first-run`, `--no-default-browser-check`,
   `--disable-sync`, `--new-window` y `--enable-automation`. Este último pone
   la barra «controlado por software de prueba automatizado» (aviso visible
   paral usuario), deja `navigator.webdriver = true` (Shoko no se disfraza de
   persona) y habilita la comprobación del punto 3. Arranca en `about:blank`.
2. **Ejecutable cerrado.** Edge (las dos ubicaciones de Program Files) y, si no
   hay Edge, Chrome. Nada más: nunca Opera GX (el navegador por defecto de
   el usuario) ni ningún otro. Un `executable` explícito debe llamarse `msedge.exe` o
   `chrome.exe`.
3. **Nunca un endpoint ajeno.** Solo se lee `DevToolsActivePort` del propio
   perfil, solo se conecta a `ws://127.0.0.1:<puerto>/devtools/browser/<id>` y,
   ANTES de usar la conexión, `Browser.getBrowserCommandLine` debe mostrar un
   único `--user-data-dir` igual al perfil de Shoko. Si no se puede comprobar,
   se falla cerrado con `policy_denied`.
4. **Reutilización.** Si el navegador de ese perfil sigue abierto de una tarea
   anterior, se reutiliza por el mismo `DevToolsActivePort` (con la misma
   comprobación). Un `DevToolsActivePort` sin nadie escuchando es obsoleto: se
   borra y se lanza un proceso nuevo.
5. **Perfil de Shoko y solo de Shoko.** El directorio se marca con
   `.shoko-profile`. Un directorio con contenido y sin esa marca (p. ej. un
   perfil real copiado) o dentro de los datos de usuario de un navegador
   instalado se rechaza con `policy_denied`.
6. **Nada de secretos.** Nunca se leen cookies, almacenamiento, contraseñas
   guardadas ni autocompletado (no se usa `Network.getCookies`, `Storage.*`,
   `DOMStorage.*`, `IndexedDB.*`, `CacheStorage.*`…). Nunca se escribe en campos
   de contraseña, código de un solo uso o pago (`policy_denied`), ni se
   devuelve su valor en una observación.
7. **Guardián de envíos.** Cada objetivo adjunto (páginas por auto-attach del
   navegador, iframes fuera de proceso y workers por auto-attach de la página,
   todos con `waitForDebuggerOnStart`) arma `Fetch.enable` en la etapa
   `Request` ANTES de reanudarse. Se dejan pasar GET/HEAD/OPTIONS, `data:` y
   `blob:`, loopback (si `allow_loopback_submit`) y los orígenes de
   `set_submit_policy()`; todo lo demás se falla con `BlockedByClient` y se
   anota `{origin, method}`. Una página o iframe cuyo guardián no se pudo armar
   (Fetch.enable O su auto-attach anidado) se queda pausada (fail closed) y no
   admite acciones. Los workers dedicados pasan por el `Fetch` de su página
   (medido en Edge 153). Los orígenes autorizados se escriben en ASCII
   (punycode `xn--`): un host no ASCII se rechaza para no depender de la
   diferencia IDNA 2003 (Python) / UTS46 (Chrome).
   Límites conocidos: no cubre WebSocket/WebRTC ni datos dentro de una URL GET
   (p. ej. un formulario `method=get`); por eso cada `WebElement` expone
   `form_method` y `form_action_origin` para que la política decida antes.
7b. **El guardián falla CERRADO.** Vive en la conexión CDP: si esa conexión se
   pierde sin que Shoko la cierre (caída, error de protocolo, mensaje
   gigante), el navegador propio se TERMINA en el acto —antes de que este lado
   envíe su cierre cuando el corte lo decide Shoko— y se anota en
   `guard_failures()`; la siguiente acción da `browser_unavailable`
   (`guard_lost`) hasta que `ensure()` relanza limpio. Un mensaje CDP que
   excede el límite (p. ej. el cuerpo de un POST de 40 MiB dentro de
   `Fetch.requestPaused`) no tira la conexión: se descarta por trozos y la
   petición se falla (o se deja pasar si su URL y método, leídos de la cabeza
   del mensaje, están autorizados).
8. **Descargas.** Denegadas por defecto (`Browser.setDownloadBehavior deny`).
   Solo `download()` las habilita, hacia una carpeta temporal única DENTRO del
   destino, y las mueve con nombre saneado sin sobrescribir (las extensiones
   que el shell de Windows interpreta, como `.library-ms` o `.lnk`, reciben el
   sufijo neutro `.download`). Solo se acepta la descarga cuya URL
   (`Browser.downloadWillBegin`) es la pedida —el `href` del enlace o la
   `url`— o una redirección suya observada por el guardián; cualquier otra que
   la página inicie se cancela, y si la pedida no llega se falla con
   `verification_failed`. `DownloadResult.source_url` dice de dónde vino.
   Lo que el navegador mostraría en vez de descargar (PDF, imagen, texto,
   JSON…) se descarga igual: mientras dura `download()`, la pestaña pausa
   también las RESPUESTAS de documentos y, solo a la pedida (2xx, GET, misma
   URL o redirección suya), le pone `Content-Disposition: attachment`; al
   terminar se vuelve a la etapa de petición sola. Sin tocar las preferencias
   del perfil. Nunca se ejecuta nada de lo descargado.
9. **Diálogos JavaScript.** Durante una tarea el núcleo recibe un diálogo con
   identidad efímera; el usuario responde desde Shoko o el navegador. Los comandos
   de página suspenden su plazo mientras el diálogo está abierto; el guardián
   de red mantiene el suyo. La respuesta se comprueba con el evento de cierre.
   Sin un manejador de tarea se conserva el descarte cerrado (`accept=False`).
10. **Cierre.** `detach()` desconecta CDP y deja el navegador abierto para la
    siguiente tarea; `close()` pide `Browser.close` al proceso propio,
    espera su salida (acotada) y, si no sale, lo termina. `close()` gana a un
    `ensure()` en curso: lo detiene (`stopped`) y no queda navegador vivo.
    OJO: el guardián de envíos y la denegación de descargas viven en la
    conexión CDP; mientras el navegador está desconectado (tras `detach()`)
    no hay guardián, así que `detach()` es para pausas entre pasos de Shoko y
    `close()` para terminar.
11. **Teclear sin desvíos.** `fill()` y `press()` comprueban el foco PROFUNDO
    por CDP (atravesando shadow roots cerradas) justo antes de teclear. Un
    vigía en el mundo aislado, instalado antes que cualquier script de la
    página, mira cada tecla: mientras Shoko escribe (`fill`) o borra
    (Backspace/Delete) bloquea que la página mueva el foco (re-enfoca el
    objetivo) y el texto va en trozos cortos con comprobación tras cada uno;
    con Enter y las teclas de navegación (que mueven el foco a propósito)
    cancela cualquier edición que fuera a caer fuera del objetivo. Si el foco
    se movió mientras se escribía, una edición iba a otro campo o un campo
    sensible cambió: `verification_failed` con `attempted=True` (nunca un
    éxito).

Identidad de los elementos: cada `snapshot()` asigna refs `w<época>.<n>` que
guardan `backendNodeId`, `nav_id` (el `loaderId` del marco principal), rol y
nombre accesibles. Antes de CADA acción se revalida: misma navegación (si no,
`navigation_changed`), el nodo se resuelve (si no, `target_gone`), sigue
conectado al documento (si no, `target_gone`) y conserva rol y nombre (si no,
`target_changed`). La lectura de la página y de los campos ocurre en un mundo
aislado, donde el JavaScript de la página no puede falsear las propiedades
nativas. El contenido de la página es dato NO confiable.

Solo se observa el marco principal (los elementos dentro de iframes no reciben
ref). Solo Windows: en otras plataformas `ensure()` falla cerrado con
`unavailable_platform`.
"""

from __future__ import annotations

import asyncio
import base64
import collections
import contextlib
import hashlib
import ipaddress
import json
import mimetypes
import logging
import os
import ntpath
import re
import shutil
import struct
import subprocess
import tempfile
import time
import unicodedata
import uuid
from dataclasses import dataclass
from typing import Any, Final, Iterable
from urllib.parse import urlsplit, urlunsplit

from asuna.hands.cdp.client import OVERSIZED_EVENT, CdpConnection, EventStream
from asuna.hands.models import Capture, HandsError, Rect
from asuna.hands.ports import DownloadResult, PageInfo, WebActionResult, WebElement, WebSnapshot

logger = logging.getLogger(__name__)

# --- constantes ------------------------------------------------------------

PROFILE_MARKER: Final = ".shoko-profile"
_MARKER_TEXT: Final = "Perfil dedicado del navegador de Shoko (Manos). No usar con otro navegador.\n"
PORT_FILE: Final = "DevToolsActivePort"
ALLOWED_EXECUTABLES: Final[frozenset[str]] = frozenset({"msedge.exe", "chrome.exe"})

LAUNCH_TIMEOUT_S: Final = 25.0
CONNECT_TIMEOUT_S: Final = 5.0
CALL_TIMEOUT_S: Final = 10.0
SETUP_TIMEOUT_S: Final = 10.0
NAV_GRACE_S: Final = 0.6  # ventana para que una acción empiece a navegar
NAV_WAIT_S: Final = 5.0  # espera máxima de una navegación provocada por una acción
CLOSE_WAIT_S: Final = 10.0
KILL_WAIT_S: Final = 5.0
ENSURE_STOP_WAIT_S: Final = 15.0  # close() espera así a que un ensure() cancelado limpie
TEXT_EXCERPT_CHARS: Final = 4000
VALUE_MAX_CHARS: Final = 2000
NAME_MAX_CHARS: Final = 500
HREF_MAX_CHARS: Final = 8192
LINK_HREF_MAX_CHARS: Final = 2_100_000  # Chrome acepta URLs de hasta 2 MB
FIELD_READ_MAX_CHARS: Final = 1_000_000  # valor más largo que se lee de un campo
FILL_MAX_CHARS: Final = 100_000
FILL_CHUNK_CHARS: Final = 8  # trozo de texto entre comprobaciones del foco
# Cada inserción cuesta más cuanto más largo es el campo: un texto largo va en
# a lo más estos trozos (con 8 caracteres hasta 2048; 100 000 caracteres, ~4 s).
FILL_MAX_CHUNKS: Final = 256
GUARD_TTL_MS: Final = 5000  # el vigía se desarma solo si Shoko deja de renovarlo
MAX_BLOCKED: Final = 200
MAX_GUARD_FAILURES: Final = 50
REF_EPOCHS_KEPT: Final = 3
ENRICH_CONCURRENCY: Final = 16
HEADLESS_WINDOW: Final = "1280,900"
_WORLD_NAME: Final = "shoko-manos"
# Límites del WebSocket de CDP: por encima de CDP_MAX_MESSAGE_BYTES un mensaje
# se descarta por trozos (sin tirar la conexión); por encima del tope de
# descarte la conexión se corta y el navegador propio se termina.
CDP_MAX_MESSAGE_BYTES: Final = 32 * 1024 * 1024
CDP_SKIP_LIMIT_BYTES: Final = 4 * 1024 * 1024 * 1024
DOWNLOAD_MISMATCH_GRACE_S: Final = 3.0  # espera a la descarga pedida tras ver otra
MAX_REDIRECT_WATCH: Final = 2000

KEEP_ROLES: Final[frozenset[str]] = frozenset({
    "button", "link", "textbox", "searchbox", "combobox", "checkbox", "radio",
    "menuitem", "menuitemcheckbox", "menuitemradio", "tab", "option", "listbox",
    "switch", "slider", "spinbutton", "heading",
})
_CHECKABLE_ROLES: Final = frozenset({"checkbox", "radio", "switch", "menuitemcheckbox", "menuitemradio"})
TEXT_INPUT_TYPES: Final[frozenset[str]] = frozenset({"text", "search", "email", "url", "tel", "number"})
_NO_VALUE_INPUT_TYPES: Final = frozenset({"password", "file", "hidden"})
SAFE_METHODS: Final[frozenset[str]] = frozenset({"GET", "HEAD", "OPTIONS"})
_ALWAYS_OK_SCHEMES: Final = frozenset({"data", "blob"})
_DEFAULT_PORTS: Final = {"http": 80, "https": 443, "ws": 80, "wss": 443}
_WORKER_TYPES: Final = frozenset({"service_worker", "shared_worker"})

_KEYS: Final[dict[str, tuple[str, str, int, str]]] = {
    "Enter": ("Enter", "Enter", 13, "\r"),
    "Tab": ("Tab", "Tab", 9, ""),
    "Escape": ("Escape", "Escape", 27, ""),
    "Backspace": ("Backspace", "Backspace", 8, ""),
    "Delete": ("Delete", "Delete", 46, ""),
    "ArrowUp": ("ArrowUp", "ArrowUp", 38, ""),
    "ArrowDown": ("ArrowDown", "ArrowDown", 40, ""),
    "ArrowLeft": ("ArrowLeft", "ArrowLeft", 37, ""),
    "ArrowRight": ("ArrowRight", "ArrowRight", 39, ""),
    "Home": ("Home", "Home", 36, ""),
    "End": ("End", "End", 35, ""),
    "PageUp": ("PageUp", "PageUp", 33, ""),
    "PageDown": ("PageDown", "PageDown", 34, ""),
}
_KEY_ALIASES: Final = {
    "return": "Enter", "esc": "Escape", "up": "ArrowUp", "down": "ArrowDown",
    "left": "ArrowLeft", "right": "ArrowRight", "del": "Delete", "pgup": "PageUp",
    "pgdn": "PageDown",
}
# Teclas permitidas aunque el foco esté en un campo sensible (no editan).
_KEYS_SAFE_ON_SENSITIVE: Final = frozenset({"Tab", "Escape"})
# Teclas que editan el campo con foco: el vigía bloquea cualquier cambio de
# foco mientras se envían (las demás mueven el foco a propósito: se vigilan).
_KEYS_STRICT: Final = frozenset({"Backspace", "Delete"})

# --- funciones puras (probadas sin navegador) --------------------------------


def candidate_executables(environ: dict[str, str] | None = None) -> tuple[str, ...]:
    """Rutas candidatas en orden: Edge (x86 y x64) y luego Chrome. Nada más."""
    env = os.environ if environ is None else environ
    pf86 = env.get("ProgramFiles(x86)") or r"C:\Program Files (x86)"
    pf64 = env.get("ProgramW6432") or env.get("ProgramFiles") or r"C:\Program Files"
    edge_roots = [pf86] + ([pf64] if pf64 != pf86 else [])
    chrome_roots = [pf64] + ([pf86] if pf86 != pf64 else [])
    edge = [os.path.join(root, "Microsoft", "Edge", "Application", "msedge.exe") for root in edge_roots]
    chrome = [os.path.join(root, "Google", "Chrome", "Application", "chrome.exe") for root in chrome_roots]
    return tuple(edge + chrome)


def discover_executable(environ: dict[str, str] | None = None, *,
                        is_file: Any = os.path.isfile) -> str | None:
    for candidate in candidate_executables(environ):
        if is_file(candidate):
            return candidate
    return None


def validate_executable(path: str, *, is_file: Any = os.path.isfile) -> str:
    """Un ejecutable explícito solo puede ser Edge o Chrome, absoluto y real."""
    if not isinstance(path, str) or not path or not os.path.isabs(path):
        raise HandsError("invalid_args", "el ejecutable debe ser una ruta absoluta")
    if os.path.basename(path).lower() not in ALLOWED_EXECUTABLES:
        raise HandsError("policy_denied", "solo se permite Edge o Chrome",
                         detail={"reason": "executable_not_allowed"})
    if not is_file(path):
        raise HandsError("browser_unavailable", "el navegador no está instalado ahí",
                         detail={"reason": "no_browser"})
    return path


def build_launch_args(executable: str, profile_dir: str, *, headless: bool) -> list[str]:
    args = [
        executable,
        f"--user-data-dir={profile_dir}",
        "--remote-debugging-port=0",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-sync",
        "--new-window",
        "--enable-automation",
    ]
    # Edge puede relanzarse para salir de la capa de compatibilidad de Windows.
    # Conservamos el proceso que lanzamos para supervisarlo y cerrarlo con certeza.
    # Mismo argumento usado por Microsoft Playwright (chromiumSwitches.ts).
    if ntpath.basename(executable).casefold() == "msedge.exe":
        args.append("--edge-skip-compat-layer-relaunch")
    if headless:
        args += ["--headless=new", f"--window-size={HEADLESS_WINDOW}"]
    args.append("about:blank")
    return args


def _forbidden_profile_roots(environ: dict[str, str] | None = None) -> tuple[str, ...]:
    env = os.environ if environ is None else environ
    local = env.get("LOCALAPPDATA")
    roaming = env.get("APPDATA")
    roots: list[str] = []
    if local:
        roots += [os.path.join(local, *parts) for parts in (
            ("Microsoft", "Edge"), ("Microsoft", "Edge Beta"), ("Microsoft", "Edge Dev"),
            ("Microsoft", "Edge SxS"), ("Google",), ("Chromium",), ("BraveSoftware",),
            ("Vivaldi",), ("Opera Software",), ("Programs", "Opera GX"), ("Programs", "Opera"),
            ("Yandex",), ("Mozilla",),
        )]
    if roaming:
        roots += [os.path.join(roaming, "Opera Software"), os.path.join(roaming, "Mozilla")]
    return tuple(os.path.normcase(os.path.abspath(root)) for root in roots)


def _inside(path: str, roots: Iterable[str]) -> bool:
    for root in roots:
        if path == root or path.startswith(root.rstrip("\\/") + os.sep):
            return True
    return False


def prepare_profile_dir(path: str, *, environ: dict[str, str] | None = None) -> str:
    """Valida el perfil dedicado y lo crea (con su marca) si falta.

    Bloqueante (E/S de disco): llamar desde un hilo.
    """
    if not isinstance(path, str) or not path.strip() or not os.path.isabs(path):
        raise HandsError("invalid_args", "el perfil debe ser una ruta absoluta")
    full = os.path.abspath(path)
    forbidden = _forbidden_profile_roots(environ)
    for candidate in {os.path.normcase(full), os.path.normcase(os.path.realpath(full))}:
        if _inside(candidate, forbidden):
            raise HandsError("policy_denied", "ese directorio pertenece a un navegador instalado",
                             detail={"reason": "browser_user_data"})
    marker = os.path.join(full, PROFILE_MARKER)
    if os.path.isdir(full):
        if os.path.isfile(marker):
            return full
        with os.scandir(full) as entries:
            if any(True for _ in entries):
                raise HandsError("policy_denied", "el directorio no es un perfil de Shoko",
                                 detail={"reason": "not_shoko_profile"})
    elif os.path.exists(full):
        raise HandsError("invalid_args", "el perfil no es un directorio")
    else:
        os.makedirs(full, exist_ok=True)
    with contextlib.suppress(FileExistsError):
        with open(marker, "x", encoding="utf-8", newline="\n") as handle:
            handle.write(_MARKER_TEXT)
    return full


def _is_marked_profile(path: str) -> bool:
    return (isinstance(path, str) and os.path.isabs(path)
            and os.path.isfile(os.path.join(path, PROFILE_MARKER)))


_BROWSER_PATH_RE: Final = re.compile(r"/devtools/browser/[A-Za-z0-9-]{1,64}")


def parse_devtools_active_port(text: str) -> tuple[int, str]:
    """`DevToolsActivePort` = «puerto\\n/devtools/browser/<id>»."""
    lines = [line.strip() for line in str(text).splitlines()]
    if len(lines) < 2:
        raise HandsError("browser_unavailable", "DevToolsActivePort incompleto",
                         detail={"reason": "port_file"})
    try:
        port = int(lines[0])
    except ValueError:
        raise HandsError("browser_unavailable", "DevToolsActivePort inválido",
                         detail={"reason": "port_file"}) from None
    if not 1 <= port <= 65535 or not _BROWSER_PATH_RE.fullmatch(lines[1]):
        raise HandsError("browser_unavailable", "DevToolsActivePort inválido",
                         detail={"reason": "port_file"})
    return port, lines[1]


def _same_path(a: str, b: str) -> bool:
    a = a.strip().strip('"')
    return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def _idna_host(host: str) -> str | None:
    host = host.lower()
    if host.isascii():
        return host
    try:
        return host.encode("idna").decode("ascii")
    except UnicodeError:
        return None


def normalize_origin(url: str) -> str | None:
    """`scheme://host[:puerto]` en minúsculas y sin puerto por defecto, o None."""
    if not isinstance(url, str):
        return None
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    if scheme not in _DEFAULT_PORTS:
        return None
    host = parts.hostname
    if not host:
        return None
    host = _idna_host(host)
    if host is None:
        return None
    shown = f"[{host}]" if ":" in host else host
    if port is None or port == _DEFAULT_PORTS[scheme]:
        return f"{scheme}://{shown}"
    return f"{scheme}://{shown}:{port}"


_POLICY_HOST_RE: Final = re.compile(
    r"[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?(?:\.[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?)*")


def _policy_host_ok(host: str) -> bool:
    """Host de la política: IP literal o nombre ASCII (punycode) sin rarezas."""
    if not host or not host.isascii():
        return False
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    return len(host) <= 253 and _POLICY_HOST_RE.fullmatch(host) is not None


def normalize_submit_policy(origins: Iterable[str]) -> frozenset[str]:
    """Orígenes http(s) exactos (sin ruta, consulta ni comodines).

    El host debe venir en ASCII (punycode `xn--…` para dominios
    internacionales): Python usa IDNA 2003 y Chrome UTS46, y un mismo texto
    Unicode puede acabar en dominios distintos (`faß.de` → `fass.de` frente a
    `xn--fa-hia.de`). Ante la duda, se rechaza.
    """
    if isinstance(origins, str):
        raise HandsError("invalid_args", "set_submit_policy espera una tupla de orígenes")
    result: set[str] = set()
    for origin in origins:
        if not isinstance(origin, str) or len(origin) > 300 or "*" in origin:
            raise HandsError("invalid_args", "origen inválido")
        if not origin.isascii():
            raise HandsError("invalid_args", "un origen autorizado se escribe en ASCII (punycode xn--)",
                             detail={"reason": "non_ascii_host"})
        try:
            parts = urlsplit(origin.strip())
        except ValueError:
            raise HandsError("invalid_args", "origen inválido") from None
        if parts.scheme.lower() not in ("http", "https") or parts.path not in ("", "/") \
                or parts.query or parts.fragment or parts.username or parts.password:
            raise HandsError("invalid_args", "un origen es scheme://host[:puerto]")
        if not _policy_host_ok((parts.hostname or "").lower()):
            raise HandsError("invalid_args", "host de origen inválido", detail={"reason": "host"})
        normalized = normalize_origin(origin)
        if normalized is None:
            raise HandsError("invalid_args", "origen inválido")
        result.add(normalized)
    if len(result) > 100:
        raise HandsError("invalid_args", "demasiados orígenes autorizados")
    return frozenset(result)


def is_loopback_host(host: str) -> bool:
    host = (host or "").strip("[]").lower()
    if host == "localhost":
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    # IPv4 mapeada (::ffff:127.0.0.1): se decide por la IPv4, igual en toda versión de Python.
    mapped = getattr(address, "ipv4_mapped", None)
    return bool(mapped.is_loopback) if mapped is not None else bool(address.is_loopback)


def submission_allowed(url: str, method: str, *, allow_loopback: bool,
                       allowed_origins: frozenset[str]) -> bool:
    """Decisión pura del guardián de envíos: True = dejar pasar la petición."""
    if str(method or "").upper() in SAFE_METHODS:
        return True
    try:
        parts = urlsplit(str(url or ""))
    except ValueError:
        return False
    if parts.scheme.lower() in _ALWAYS_OK_SCHEMES:
        return True
    if not (parts.hostname or "").isascii():
        return False  # Chrome siempre manda punycode: algo no ASCII no es de fiar
    origin = normalize_origin(str(url))
    if origin is None:
        return False
    if allow_loopback and is_loopback_host(parts.hostname or ""):
        return True
    return origin in allowed_origins


def _blocked_record(url: str, method: str) -> dict[str, str]:
    origin = normalize_origin(url)
    if origin is None:
        try:
            scheme = urlsplit(url).scheme.lower()
        except ValueError:
            scheme = ""
        origin = f"{scheme}:" if scheme.isalnum() and len(scheme) <= 20 else "unknown"
    clean_method = re.sub(r"[^A-Z]", "", str(method or "").upper())[:16] or "UNKNOWN"
    return {"origin": origin, "method": clean_method}


def validate_navigation_url(url: str) -> str:
    """Solo http, https y about:blank; sin credenciales en la URL."""
    if not isinstance(url, str) or not url or len(url) > 8192:
        raise HandsError("invalid_args", "URL inválida")
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in url):
        raise HandsError("invalid_args", "URL con espacios o caracteres de control")
    if url == "about:blank":
        return url
    try:
        parts = urlsplit(url)
        parts.port  # noqa: B018 - valida el puerto
    except ValueError:
        raise HandsError("invalid_args", "URL inválida") from None
    if parts.scheme.lower() not in ("http", "https"):
        raise HandsError("policy_denied", "solo se navega a http, https o about:blank",
                         detail={"reason": "scheme"})
    if not parts.hostname:
        raise HandsError("invalid_args", "URL sin host")
    if parts.username is not None or parts.password is not None:
        raise HandsError("policy_denied", "la URL no puede llevar credenciales",
                         detail={"reason": "credentials"})
    return url


_SENSITIVE_AUTOCOMPLETE: Final = {
    "current-password": "password", "new-password": "password", "one-time-code": "one_time_code",
}
# Palabras completas (se comparan tras partir por lo que no es letra o dígito):
# así «NIP» o «PIN» cuentan, pero «spinner» o «snippet» no.
_SENSITIVE_TOKENS: Final = frozenset({
    "password", "passwd", "pwd", "passcode", "passphrase", "contrasena", "otp", "totp", "2fa", "mfa",
    "pin", "nip", "cvv", "cvv2", "cvc", "cvc2", "csc", "cvn", "iban", "clabe", "token",
})
# Subcadenas del texto compacto (sin espacios ni signos). Solo frases que en un
# formulario casi siempre son secretas o de pago; «código» o «clave» sueltos
# dentro de otra frase NO cuentan («Código postal», «Palabra clave»).
_SENSITIVE_SUBSTRINGS: Final = (
    "password", "passwd", "passphrase", "contrasen", "cardnumber", "cardnum", "cardno", "ccnumber",
    "creditcard", "debitcard", "cardholder", "securitycode", "securitypin", "onetimecode",
    "codigodeseguridad", "numerodetarjeta", "tarjeta", "verificationcode", "codigodeverificacion",
    "codigosms", "smscode", "codigodeacceso", "codigodinamico", "clavedeacceso", "clavesecreta",
    "clavedinamica", "clavedeseguridad", "claveelectronica", "clavepersonal", "clavebancaria",
    "claveinterbancaria", "clavedefirma",
)
# Etiquetas que, SOLAS, son secretas («Clave:» en un formulario de acceso de México).
_SENSITIVE_WHOLE: Final = frozenset({"clave"})


def _fold(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", str(text or ""))
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch)).lower()


def classify_sensitive_field(*, tag: str, input_type: str = "", autocomplete: str = "",
                             name_attr: str = "", id_attr: str = "", label: str = "") -> str | None:
    """«password» | «one_time_code» | «payment» | «sensitive_name» | None.

    Falla cerrado: ante la duda, el campo se trata como sensible y Shoko no
    escribe en él (`policy_denied`).
    """
    tag = str(tag or "").lower()
    if tag == "input" and str(input_type or "").lower() == "password":
        return "password"
    for token in str(autocomplete or "").lower().split():
        if token in _SENSITIVE_AUTOCOMPLETE:
            return _SENSITIVE_AUTOCOMPLETE[token]
        if token.startswith("cc-"):
            return "payment"
    for text in (name_attr, id_attr, label):
        folded = _fold(text)
        if not folded:
            continue
        compact = re.sub(r"[^a-z0-9]", "", folded)
        if any(sub in compact for sub in _SENSITIVE_SUBSTRINGS):
            return "sensitive_name"
        words = [w for w in re.split(r"[^a-z0-9]+", folded) if w]
        if set(words) & _SENSITIVE_TOKENS or " ".join(words) in _SENSITIVE_WHOLE:
            return "sensitive_name"
    return None


_RESERVED_NAMES: Final = frozenset(
    {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
    | {f"COM{i}" for i in range(10)} | {f"LPT{i}" for i in range(10)}
    | {f"COM{c}" for c in "¹²³"} | {f"LPT{c}" for c in "¹²³"}
)
_BIDI_AND_INVISIBLE: Final = re.compile("[\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]")
# Extensiones que el shell de Windows interpreta con solo ver la carpeta
# (fugas NTLM, redirecciones del Explorador, ClickOnce\u2026): se neutralizan.
SHELL_EXTENSIONS: Final[frozenset[str]] = frozenset({
    ".lnk", ".url", ".scf", ".library-ms", ".search-ms", ".searchconnector-ms", ".theme",
    ".themepack", ".desktopthemepack", ".settingcontent-ms", ".appref-ms", ".application",
    ".website", ".pif", ".desklink", ".mapimail",
})
_SHELL_NAMES: Final = frozenset({"desktop.ini", "thumbs.db", "autorun.inf", "folder.htt"})
_CLSID_EXT: Final = re.compile(r"\.\{[0-9a-fA-F-]{36}\}$")
NEUTRAL_SUFFIX: Final = ".download"


def sanitize_download_name(name: str, *, max_len: int = 150) -> str:
    """Nombre seguro para Windows a partir del nombre sugerido (dato NO confiable)."""
    text = unicodedata.normalize("NFC", str(name or ""))
    text = re.split(r"[\\/]", text)[-1]
    text = _BIDI_AND_INVISIBLE.sub("", text)
    text = "".join("_" if (ord(ch) < 32 or ord(ch) == 0x7F or ch in '<>:"|?*') else ch for ch in text)
    text = text.strip().rstrip(" .")
    if not text or set(text) <= {"."}:
        text = "descarga"
    stem, dot, _rest = text.partition(".")
    if stem.upper().rstrip(" ") in _RESERVED_NAMES:
        text = "_" + text
    if text.lower() in _SHELL_NAMES:
        text = "_" + text
    neutral = os.path.splitext(text)[1].lower() in SHELL_EXTENSIONS or _CLSID_EXT.search(text) is not None
    limit = max_len - (len(NEUTRAL_SUFFIX) if neutral else 0)
    if len(text) > limit:
        base, ext = os.path.splitext(text)
        if len(ext) > 20 or len(ext) >= limit:
            ext = ""
        text = base[: limit - len(ext)].rstrip(" .") + ext
        if not text.strip(". "):
            text = "descarga"
    if neutral:
        text += NEUTRAL_SUFFIX
    return text


def collision_name(name: str, n: int) -> str:
    """«informe.txt» → «informe (n).txt»."""
    stem, ext = os.path.splitext(name)
    if not stem:
        stem, ext = ext, ""
    return f"{stem} ({n}){ext}"


def reserve_destination(dest_dir: str, name: str, *, max_tries: int = 999) -> tuple[str, bool]:
    """Reserva de forma atómica (`O_EXCL`) un nombre libre en `dest_dir`.

    Devuelve `(ruta, renombrado)`. Nunca sobrescribe: el archivo vacío creado
    aquí es el que después reemplaza `os.replace`. Bloqueante.
    """
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
    for attempt in range(1, max_tries + 1):
        candidate = name if attempt == 1 else collision_name(name, attempt)
        path = os.path.join(dest_dir, candidate)
        try:
            fd = os.open(path, flags, 0o600)
        except FileExistsError:
            continue
        except OSError:
            raise HandsError("io_error", "no se pudo reservar el nombre de destino",
                             detail={"reason": "reserve"}) from None
        os.close(fd)
        return path, attempt > 1
    raise HandsError("collision", "demasiados archivos con ese nombre")


def png_dimensions(data: bytes) -> tuple[int, int]:
    if len(data) < 24 or data[:8] != b"\x89PNG\r\n\x1a\n" or data[12:16] != b"IHDR":
        raise HandsError("verification_failed", "la captura no es un PNG válido",
                         detail={"reason": "png"})
    width, height = struct.unpack(">II", data[16:24])
    return int(width), int(height)


def clickable_point(quads: Iterable[Iterable[float]], viewport_w: float,
                    viewport_h: float) -> tuple[float, float] | None:
    """Centro del primer cuadrilátero visible, recortado a la ventana."""
    for quad in quads:
        values = [float(v) for v in quad]
        if len(values) != 8:
            continue
        points = [(min(max(values[i], 0.0), viewport_w), min(max(values[i + 1], 0.0), viewport_h))
                  for i in range(0, 8, 2)]
        area = 0.0
        for i in range(4):
            x1, y1 = points[i]
            x2, y2 = points[(i + 1) % 4]
            area += x1 * y2 - x2 * y1
        if abs(area) / 2 < 1.0:
            continue
        return sum(p[0] for p in points) / 4, sum(p[1] for p in points) / 4
    return None


def normalize_key(key: str) -> str:
    if not isinstance(key, str) or not key:
        raise HandsError("invalid_args", "tecla inválida")
    for known in _KEYS:
        if known.lower() == key.lower():
            return known
    alias = _KEY_ALIASES.get(key.lower())
    if alias:
        return alias
    raise HandsError("invalid_args", "tecla no permitida", detail={"reason": "key"})


def _as_attempted(exc: HandsError) -> HandsError:
    if exc.attempted:
        return exc
    return HandsError(exc.code, str(exc), attempted=True, detail=dict(exc.detail))


def _not_attempted(exc: HandsError) -> HandsError:
    """Falla ANTES de cualquier efecto (lecturas, revalidación): `attempted=False`.

    La conexión marca `attempted=True` en todo comando enviado (no sabe si
    tenía efecto); aquí se corrige para las fases que solo leen o preparan.
    """
    if not exc.attempted:
        return exc
    return HandsError(exc.code, str(exc), attempted=False, detail=dict(exc.detail))


def split_text_chunks(text: str, size: int | None = None) -> list[str]:
    """Parte el texto en trozos sin separar «\\r\\n».

    Sin `size`: `FILL_CHUNK_CHARS` caracteres, salvo que eso dé más de
    `FILL_MAX_CHUNKS` trozos (entonces trozos más grandes)."""
    if size is None:
        size = max(FILL_CHUNK_CHARS, -(-len(text) // FILL_MAX_CHUNKS))
    if size < 1:
        raise HandsError("invalid_args", "tamaño de trozo inválido")
    chunks: list[str] = []
    i, n = 0, len(text)
    while i < n:
        j = min(n, i + size)
        if j < n and text[j - 1] == "\r" and text[j] == "\n":
            j += 1
        chunks.append(text[i:j])
        i = j
    return chunks


def text_is_encodable(text: str) -> bool:
    """False si el texto no es UTF-8 válido (p. ej. un surrogate suelto)."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _url_key(url: str) -> str:
    """URL comparable: sin fragmento y con esquema/host en minúsculas."""
    try:
        parts = urlsplit(str(url or ""))
    except ValueError:
        return str(url or "")
    if parts.scheme.lower() in ("http", "https"):
        return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path or "/", parts.query, ""))
    return urlunsplit((parts.scheme.lower(), parts.netloc, parts.path, parts.query, ""))


def download_url_matches(expected: str, actual: str,
                         chain: dict[str, tuple[str, str | None]] | None = None) -> bool:
    """¿La descarga que empezó (`actual`) es la pedida (`expected`)?

    Coincide si es la misma URL (sin fragmento) o si `actual` es una
    redirección de `expected` observada por el guardián: `chain` va de
    `requestId` a `(url, redirectedRequestId)` (eventos `Fetch.requestPaused`).
    """
    want, got = _url_key(expected), _url_key(actual)
    if not want or not got:
        return False
    if want == got:
        return True
    for request_id, (url, _parent) in (chain or {}).items():
        if _url_key(url) != got:
            continue
        current: str | None = request_id
        for _hop in range(32):
            if current is None or current not in chain:
                break
            url_here, parent = chain[current]
            if _url_key(url_here) == want:
                return True
            current = parent
    return False


def attachment_headers(headers: Any) -> list[dict[str, str]] | None:
    """Cabeceras de respuesta con `Content-Disposition: attachment`.

    Conserva los parámetros (p. ej. `filename`) de un `inline; …` y deja una
    sola cabecera de ese nombre. None si la respuesta ya era una descarga (no
    hay nada que cambiar) o si las cabeceras no tienen la forma esperada.
    """
    if not isinstance(headers, list):
        return None
    result: list[dict[str, str]] = []
    found = False
    for header in headers:
        if not isinstance(header, dict):
            return None
        name, value = str(header.get("name") or ""), str(header.get("value") or "")
        if name.lower() == "content-disposition":
            if found:
                continue
            found = True
            kind, sep, rest = value.partition(";")
            if kind.strip().lower() == "attachment":
                return None
            value = "attachment" + (";" + rest if sep else "")
        result.append({"name": name, "value": value})
    if not found:
        result.append({"name": "Content-Disposition", "value": "attachment"})
    return result


def guard_problem(state: Any, *, lock: bool) -> str | None:
    """Motivo cerrado si el vigía del mundo aislado vio un desvío; None si no.

    `lock=True` (escribir, Backspace, Delete): el foco NO debió moverse ni un
    instante y no debió entrar texto fuera del objetivo. `lock=False` (Enter y
    teclas de navegación): mover el foco es lo esperado; cuentan un campo
    sensible que cambió y una edición que iba a caer fuera del objetivo.
    """
    if not isinstance(state, dict) or state.get("missing") or not state.get("owned", False):
        return "guard_lost"
    if state.get("sens"):
        return "sensitive_changed"
    if state.get("elsewhere"):
        return "input_elsewhere"
    if not lock:
        return None
    if state.get("moved") or state.get("blocked") or not state.get("focused"):
        return "focus_moved"
    target = state.get("target")
    if isinstance(target, dict) and classify_sensitive_field(
            tag=str(target.get("tag") or ""), input_type=str(target.get("type") or ""),
            autocomplete=str(target.get("ac") or ""), name_attr=str(target.get("name") or ""),
            id_attr=str(target.get("id") or ""), label=str(target.get("al") or "")) is not None:
        return "target_sensitive"
    return None


def _guard_error(problem: str, state: Any) -> HandsError:
    """Error de un desvío visto por el vigía (sin contenido: solo el motivo)."""
    prevented = bool(isinstance(state, dict) and state.get("blocked")) and problem == "focus_moved"
    return HandsError("verification_failed", "la página desvió el foco o el texto mientras Shoko tecleaba",
                      detail={"reason": problem, "prevented": prevented})


def _require_windows() -> None:
    if os.name != "nt":
        raise HandsError("unavailable_platform", "el navegador de Manos solo existe en Windows")


# --- funciones de disco (se llaman en hilos) ---------------------------------


def _read_small_file(path: str, limit: int = 4096) -> str | None:
    try:
        with open(path, "rb") as handle:
            data = handle.read(limit)
    except FileNotFoundError:
        return None
    except OSError:
        return None
    return data.decode("utf-8", errors="replace")


def _remove_quiet(path: str) -> None:
    with contextlib.suppress(FileNotFoundError, OSError):
        os.remove(path)


def _popen(args: list[str]) -> subprocess.Popen[bytes]:
    try:
        return subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, close_fds=True)
    except OSError:
        raise HandsError("browser_unavailable", "no se pudo lanzar el navegador",
                         detail={"reason": "launch"}) from None


def _kill_launched(future: "asyncio.Future[subprocess.Popen[bytes]]") -> None:
    if future.cancelled() or future.exception() is not None:
        return
    proc = future.result()
    with contextlib.suppress(Exception):
        proc.kill()
    with contextlib.suppress(Exception):  # recoger el código de salida fuera del bucle
        future.get_loop().run_in_executor(None, _quiet_wait, proc)


def _quiet_wait(proc: subprocess.Popen[bytes]) -> None:
    with contextlib.suppress(Exception):
        proc.wait(KILL_WAIT_S)


def _hash_file(path: str) -> tuple[int, str]:
    digest = hashlib.sha256()
    size = 0
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            size += len(chunk)
            digest.update(chunk)
    return size, digest.hexdigest()


def prepare_download_directory(dest_dir: str) -> None:
    """Prepare the task's approved destination, rejecting directory redirects."""
    from pathlib import Path
    dest = Path(dest_dir)
    if not dest.is_absolute():
        raise HandsError("invalid_args", "El destino debe ser absoluto.")
    for part in (*reversed(dest.parents), dest):
        if part.is_symlink() or part.is_junction():
            raise HandsError("out_of_scope", "La carpeta de descargas es un enlace a otra ubicación.")
    try:
        dest.mkdir(parents=True, exist_ok=True)
    except OSError:
        raise HandsError("io_error", "No pude preparar la carpeta de descargas.") from None


def _move_download(src: str, temp_dir: str, dest_dir: str, suggested: str) -> tuple[str, bool]:
    """Mueve la descarga a `dest_dir` con nombre saneado y sin sobrescribir."""
    real_src = os.path.realpath(src)
    real_tmp = os.path.realpath(temp_dir)
    if os.path.dirname(real_src) != real_tmp or not os.path.isfile(real_src) or os.path.islink(src):
        raise HandsError("io_error", "la descarga no está donde se esperaba",
                         detail={"reason": "download_path"})
    name = sanitize_download_name(suggested)
    prepare_download_directory(dest_dir)
    final, renamed = reserve_destination(dest_dir, name)
    try:
        os.replace(real_src, final)
    except OSError:
        _remove_quiet(final)
        raise HandsError("io_error", "no se pudo mover la descarga",
                         detail={"reason": "move"}) from None
    return final, renamed


# --- procesos de Windows (ctypes puro) ---------------------------------------

_SYNCHRONIZE: Final = 0x00100000
_PROCESS_TERMINATE: Final = 0x0001
_PROCESS_QUERY_LIMITED_INFORMATION: Final = 0x1000
_WAIT_OBJECT_0: Final = 0
_TH32CS_SNAPPROCESS: Final = 0x00000002


def _kernel32() -> Any:
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k32.WaitForSingleObject.restype = wintypes.DWORD
    k32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    k32.TerminateProcess.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    k32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                               ctypes.POINTER(wintypes.DWORD)]
    k32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    return k32


def _win_open_browser_process(pid: int) -> int | None:
    """Abre un handle (esperar/terminar) SOLO si la imagen es Edge o Chrome."""
    import ctypes
    from ctypes import wintypes

    k32 = _kernel32()
    handle = k32.OpenProcess(_SYNCHRONIZE | _PROCESS_TERMINATE | _PROCESS_QUERY_LIMITED_INFORMATION,
                             False, int(pid))
    if not handle:
        return None
    buffer = ctypes.create_unicode_buffer(32768)
    size = wintypes.DWORD(len(buffer))
    ok = k32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size))
    if not ok or os.path.basename(buffer.value).lower() not in ALLOWED_EXECUTABLES:
        k32.CloseHandle(handle)
        return None
    return int(handle)


def _win_wait(handle: int, timeout_s: float) -> bool:
    k32 = _kernel32()
    return k32.WaitForSingleObject(handle, int(max(0.0, timeout_s) * 1000)) == _WAIT_OBJECT_0


def _win_terminate(handle: int) -> bool:
    return bool(_kernel32().TerminateProcess(handle, 1))


def _win_close(handle: int) -> None:
    _kernel32().CloseHandle(handle)


def _win_creation_time(handle: int) -> int | None:
    """Instante de creación (FILETIME en 100 ns) del proceso de `handle`."""
    import ctypes
    from ctypes import wintypes

    k32 = _kernel32()
    k32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(ctypes.c_ulonglong)] * 4
    k32.GetProcessTimes.restype = wintypes.BOOL
    times = [ctypes.c_ulonglong(0) for _ in range(4)]
    if not k32.GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
        return None
    return int(times[0].value)


def _toolhelp_processes() -> list[tuple[int, int, str]]:
    """`(pid, ppid, exe)` de todos los procesos (Toolhelp32, ctypes puro)."""
    import ctypes
    from ctypes import wintypes

    class ProcessEntry32W(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                    ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_size_t),
                    ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                    ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", ctypes.c_long),
                    ("dwFlags", wintypes.DWORD), ("szExeFile", ctypes.c_wchar * 260)]

    k32 = _kernel32()
    k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    for name in ("Process32FirstW", "Process32NextW"):
        getattr(k32, name).argtypes = [wintypes.HANDLE, ctypes.POINTER(ProcessEntry32W)]
        getattr(k32, name).restype = wintypes.BOOL
    snapshot = k32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    if not snapshot or snapshot == ctypes.c_void_p(-1).value:
        return []
    try:
        entry = ProcessEntry32W()
        entry.dwSize = ctypes.sizeof(ProcessEntry32W)
        found: list[tuple[int, int, str]] = []
        ok = k32.Process32FirstW(snapshot, ctypes.byref(entry))
        while ok:
            found.append((int(entry.th32ProcessID), int(entry.th32ParentProcessID), str(entry.szExeFile)))
            ok = k32.Process32NextW(snapshot, ctypes.byref(entry))
        return found
    finally:
        k32.CloseHandle(snapshot)


def _win_kill_descendants(root_pid: int, root_created: int) -> int:
    """Termina los descendientes Edge/Chrome del navegador propio.

    Un proceso cuenta como hijo solo si su padre registrado es el pid del
    padre Y nació después que él (así un pid reutilizado nunca arrastra un
    proceso ajeno). El handle del raíz lo mantiene quien llama, de modo que su
    pid no se puede reutilizar mientras tanto.
    """
    children: dict[int, list[tuple[int, str]]] = {}
    for pid, ppid, exe in _toolhelp_processes():
        children.setdefault(ppid, []).append((pid, exe))
    killed = 0
    queue: list[tuple[int, int]] = [(root_pid, root_created)]
    seen = {root_pid}
    while queue:
        parent, parent_created = queue.pop()
        for pid, exe in children.get(parent, ()):
            if pid in seen or exe.lower() not in ALLOWED_EXECUTABLES:
                continue
            seen.add(pid)
            handle = _win_open_browser_process(pid)
            if handle is None:
                continue
            try:
                created = _win_creation_time(handle)
                if created is None or created < parent_created:
                    continue
                queue.append((pid, created))
                if _win_terminate(handle):
                    killed += 1
            finally:
                _win_close(handle)
    return killed


def _reap_owned(pid: int, handle: int | None, proc: "subprocess.Popen[bytes] | None",
                port_file: str | None) -> None:
    """(En un hilo) tras terminar el navegador propio: barre su árbol, espera
    su salida (acotado), suelta el handle y borra el `DevToolsActivePort`."""
    try:
        if os.name == "nt" and handle is not None:
            created = _win_creation_time(handle)
            if created is not None:
                _win_kill_descendants(pid, created)
            _win_wait(handle, KILL_WAIT_S)
        if proc is not None:
            with contextlib.suppress(Exception):
                proc.wait(KILL_WAIT_S)
    except Exception as exc:  # noqa: BLE001 - limpieza de fondo, nunca revienta
        logger.debug("manos-cdp: barrido del navegador terminó con %s", type(exc).__name__)
    finally:
        if handle is not None:
            with contextlib.suppress(Exception):
                _win_close(handle)
        if port_file:
            _remove_quiet(port_file)


# --- JavaScript del mundo aislado --------------------------------------------

_FN_IS_CONNECTED: Final = "function () { return this.isConnected === true; }"
_FN_CONTAINS: Final = (
    "function (h) { var n = h; while (n) { if (n === this) return true;"
    " n = n.parentNode || n.host || null; } return false; }"
)
# Todas las lecturas van acotadas: una página no puede fabricar una respuesta
# CDP gigante con un valor o un atributo enorme.
_FN_SNAPSHOT: Final = """function (vcap, hcap) {
  var el = this, ga = Element.prototype.getAttribute, ha = Element.prototype.hasAttribute;
  var tag = (el.tagName || '').toLowerCase();
  var out = {inForm: false, formMethod: '', formAction: '', rect: null, disabled: false,
             value: null, href: null, ce: !!el.isContentEditable, readOnly: !!el.readOnly};
  var form = null;
  try { form = el.form || (el.closest ? el.closest('form') : null); } catch (e) { form = null; }
  if (form && form.nodeType === 1) {
    out.inForm = true;
    var m = String(ga.call(form, 'method') || 'get').slice(0, 16).toLowerCase();
    var a = String(ga.call(form, 'action') || '').slice(0, hcap);
    if (ha.call(el, 'formmethod')) m = String(ga.call(el, 'formmethod') || m).slice(0, 16).toLowerCase();
    if (ha.call(el, 'formaction')) a = String(ga.call(el, 'formaction') || a).slice(0, hcap);
    out.formMethod = (m === 'post' || m === 'dialog') ? m : 'get';
    try { out.formAction = new URL(a || location.href, el.baseURI || location.href).href.slice(0, hcap); }
    catch (e) { out.formAction = ''; }
  }
  if (el.getBoundingClientRect) { var r = el.getBoundingClientRect();
    out.rect = [r.left, r.top, r.right, r.bottom]; }
  out.disabled = !!el.disabled || ga.call(el, 'aria-disabled') === 'true';
  if (tag === 'input' || tag === 'textarea' || tag === 'select') {
    out.value = String(el.value == null ? '' : el.value).slice(0, vcap);
  } else if (el.isContentEditable) { out.value = String(el.innerText || '').slice(0, vcap); }
  if ((tag === 'a' || tag === 'area') && el.href) out.href = String(el.href).slice(0, hcap);
  return out;
}"""
_FN_FIELD_STATE: Final = """function (cap) {
  var tag = (this.tagName || '').toLowerCase(), ce = !!this.isContentEditable, v = null, n = 0;
  if (tag === 'input' || tag === 'textarea') v = String(this.value == null ? '' : this.value);
  else if (ce) v = String(this.innerText || '');
  if (v !== null) { n = v.length; if (n > cap) v = null; }
  return {tag: tag, ce: ce, disabled: !!this.disabled, readOnly: !!this.readOnly, value: v, length: n};
}"""
_FN_LINK_HREF: Final = """function (cap) {
  var tag = (this.localName || '');
  if ((tag !== 'a' && tag !== 'area') || !this.href) return {href: null};
  var h = String(this.href);
  return h.length > cap ? {long: true} : {href: h};
}"""
_FN_ROOT_ACTIVE: Final = "function () { return this.activeElement; }"

# Vigía de Manos en el mundo aislado. Se instala al crear cada documento, ANTES
# que cualquier script de la página, así que sus escuchas de captura en
# `window` corren primero y la página no puede ocultarle un evento. Solo cuenta
# eventos de confianza (`isTrusted`): un script de la página no lo engaña.
# - Modo estricto (`lock`: escribir, Backspace, Delete): si el foco intenta
#   salir del objetivo, lo devuelve al objetivo dentro del propio `blur`
#   (Chrome anula el cambio de foco en curso cuando un manejador de blur mueve
#   el foco) y lo anota; `beforeinput`/`input` fuera del objetivo se anotan (y
#   el `beforeinput` se cancela).
# - Modo vigía (Enter y teclas de navegación, que mueven el foco a propósito):
#   no bloquea el foco; solo cancela y anota un `beforeinput` fuera del objetivo.
# En ambos recuerda (sin sacarlos nunca del renderizador) los valores de los
# campos sensibles para decir si alguno cambió. Solo devuelve contadores y
# atributos acotados del objetivo.
_MONITOR_JS: Final = r"""(function () {
  'use strict';
  var W = window;
  if (W.__shokoManos) { return; }
  var D = document, P = W.performance;
  var SENS_AC = ['current-password', 'new-password', 'one-time-code'];
  var st = {t: null, lock: false, until: 0, moved: 0, blocked: 0, elsewhere: 0, roots: [], sens: []};
  function deep(t) {
    var n = t;
    for (var i = 0; i < 64 && n; i++) {
      if (!n.isConnected) { return false; }
      var r = n.getRootNode();
      if (r === D) { return D.activeElement === n; }
      if (!r || r.activeElement !== n) { return false; }
      n = r.host;
    }
    return false;
  }
  function live() {
    if (st.t === null) { return false; }
    if (P.now() > st.until) { release(); return false; }
    return true;
  }
  function refocus() { try { st.t.focus({preventScroll: true}); } catch (e) {} }
  function leave(e) {
    if (!e.isTrusted || !live()) { return; }
    st.moved++;
    if (st.lock) { st.blocked++; refocus(); }
  }
  function enter(e) {
    if (!e.isTrusted || !live() || deep(st.t)) { return; }
    st.moved++;
    if (st.lock) { st.blocked++; refocus(); }
  }
  function input(e) {
    if (!e.isTrusted || !live() || deep(st.t)) { return; }
    if (e.type === 'beforeinput') {
      st.elsewhere++;
      if (e.cancelable) { e.preventDefault(); }
    } else if (st.lock) {
      st.elsewhere++;
    }
  }
  var H = [['blur', leave], ['focusout', leave], ['focus', enter], ['focusin', enter],
           ['beforeinput', input], ['input', input]];
  function listen(node) { for (var i = 0; i < H.length; i++) { node.addEventListener(H[i][0], H[i][1], true); } }
  function unlisten(node) { for (var i = 0; i < H.length; i++) { node.removeEventListener(H[i][0], H[i][1], true); } }
  function release() {
    for (var i = 0; i < st.roots.length; i++) { unlisten(st.roots[i]); }
    st.roots = []; st.sens = []; st.t = null; st.lock = false;
  }
  function sensitive(el) {
    var tag = el.localName;
    if (tag !== 'input' && tag !== 'textarea') { return false; }
    if (tag === 'input' && String(el.type).toLowerCase() === 'password') { return true; }
    var ac = String(el.getAttribute('autocomplete') || '').toLowerCase().split(/\s+/);
    for (var i = 0; i < ac.length; i++) {
      if (SENS_AC.indexOf(ac[i]) >= 0 || ac[i].indexOf('cc-') === 0) { return true; }
    }
    return false;
  }
  function collect(root, out, depth) {
    if (depth > 16) { return; }
    var all = root.querySelectorAll('*');
    for (var i = 0; i < all.length && out.length < 500; i++) {
      var el = all[i];
      if (sensitive(el)) { out.push([el, String(el.value)]); }
      if (el.shadowRoot) { collect(el.shadowRoot, out, depth + 1); }
    }
  }
  function changed() {
    for (var i = 0; i < st.sens.length; i++) {
      if (String(st.sens[i][0].value) !== st.sens[i][1]) { return true; }
    }
    return false;
  }
  function cut(v) { v = v == null ? '' : String(v); return v.length > 256 ? v.slice(0, 256) : v; }
  function report(t) {
    var ga = Element.prototype.getAttribute, tag = String(t.localName || '');
    return {owned: st.t === t, focused: deep(t), moved: st.moved, blocked: st.blocked,
            elsewhere: st.elsewhere, sens: changed(),
            target: {tag: cut(tag), type: cut(tag === 'input' ? t.type : ''),
                     ac: cut(ga.call(t, 'autocomplete')), name: cut(ga.call(t, 'name')),
                     id: cut(ga.call(t, 'id')), al: cut(ga.call(t, 'aria-label'))}};
  }
  listen(W);
  W.__shokoManos = {
    arm: function (t, lock, ms) {
      release();
      st.t = t; st.lock = !!lock; st.until = P.now() + ms;
      st.moved = 0; st.blocked = 0; st.elsewhere = 0;
      var n = t;
      for (var i = 0; i < 64 && n; i++) {
        var r = n.getRootNode();
        if (!r || r === D) { break; }
        listen(r); st.roots.push(r); n = r.host;
      }
      var out = [];
      try { collect(D, out, 0); } catch (e) {}
      for (var j = 0; j < st.roots.length; j++) { try { collect(st.roots[j], out, 1); } catch (e) {} }
      st.sens = out;
      return report(t);
    },
    check: function (t, ms) {
      if (st.t === t) { st.until = P.now() + ms; }
      return report(t);
    },
    disarmAll: function () { release(); return true; }
  };
})();"""
_FN_GUARD_ARM: Final = "function (lock, ms) {\n" + _MONITOR_JS + "\nreturn window.__shokoManos.arm(this, lock, ms);\n}"
_FN_GUARD_CHECK: Final = (
    "function (ms) { var m = window.__shokoManos;"
    " return m ? m.check(this, ms) : {missing: true}; }"
)
_EXPR_GUARD_DISARM: Final = "(window.__shokoManos ? window.__shokoManos.disarmAll() : false)"
_FN_PREPARE: Final = """function (clear) {
  var tag = (this.tagName || '').toLowerCase();
  if (tag === 'input' || tag === 'textarea') {
    if (clear) { this.select(); return 'selected'; }
    try { var n = this.value.length; this.setSelectionRange(n, n); return 'caret'; }
    catch (e) { return 'no_caret'; }
  }
  var sel = window.getSelection(), r = document.createRange();
  r.selectNodeContents(this); if (!clear) r.collapse(false);
  sel.removeAllRanges(); sel.addRange(r);
  return clear ? 'selected' : 'caret';
}"""
_FN_READ_VALUE: Final = """function (cap) {
  var tag = (this.tagName || '').toLowerCase(), v;
  if (tag === 'input' || tag === 'textarea') v = String(this.value == null ? '' : this.value);
  else v = String(this.innerText || '');
  return v.length > cap ? {n: v.length, v: null} : {n: v.length, v: v};
}"""
_FN_FIND_OPTION: Final = """function (wanted) {
  if ((this.tagName || '').toLowerCase() !== 'select') return {error: 'not_select'};
  var opts = Array.prototype.slice.call(this.options), idx = -1, i;
  for (i = 0; i < opts.length; i++) { if (opts[i].value === wanted) { idx = i; break; } }
  if (idx < 0) {
    var t = String(wanted).trim(), hits = [];
    for (i = 0; i < opts.length; i++) {
      var label = String(opts[i].label || opts[i].text || '').trim();
      if (label === t) hits.push(i);
    }
    if (hits.length > 1) return {error: 'ambiguous'};
    if (hits.length === 1) idx = hits[0];
  }
  if (idx < 0) return {error: 'not_found'};
  if (opts[idx].disabled) return {error: 'option_disabled'};
  return {index: idx, value: String(opts[idx].value)};
}"""
_FN_APPLY_OPTION: Final = """function (idx) {
  var opts = this.options;
  if (this.multiple) { for (var i = 0; i < opts.length; i++) opts[i].selected = (i === idx); }
  else { this.selectedIndex = idx; }
  this.dispatchEvent(new Event('input', {bubbles: true}));
  this.dispatchEvent(new Event('change', {bubbles: true}));
  return true;
}"""
_FN_READ_SELECT: Final = """function (idx) {
  var o = this.options[idx];
  return {selected: !!(o && o.selected), index: this.selectedIndex, value: String(this.value)};
}"""
_FN_ELEMENT_TEXT: Final = """function (n) {
  var tag = (this.tagName || '').toLowerCase(), t;
  if (tag === 'input' || tag === 'textarea' || tag === 'select') t = String(this.value == null ? '' : this.value);
  else t = String(this.innerText || this.textContent || '');
  return t.length > n ? {t: t.slice(0, n), more: true} : {t: t, more: false};
}"""
_EXPR_PAGE_TEXT: Final = """(function (n) {
  var b = document.body || document.documentElement, t = b ? String(b.innerText || '') : '';
  return {t: t.slice(0, n), more: t.length > n, pdf: document.contentType === 'application/pdf'};
})(%d)"""

# Cabeza de un `Fetch.requestPaused` descartado por tamaño (orden de campos de
# Chrome: requestId primero; en `request`, url y luego método).
_HEAD_REQUEST_ID: Final = re.compile(r'"params"\s*:\s*\{\s*"requestId"\s*:\s*"([^"\\]{1,256})"')
_HEAD_REQUEST: Final = re.compile(
    r'"request"\s*:\s*\{\s*"url"\s*:\s*("(?:[^"\\]|\\.){0,12000}")\s*,\s*'
    r'(?:"urlFragment"\s*:\s*"(?:[^"\\]|\\.){0,12000}"\s*,\s*)?"method"\s*:\s*"([A-Za-z]{1,16})"')


def parse_oversized_request(head: str) -> tuple[str | None, str, str]:
    """`(requestId, url, método)` de la cabeza de un `Fetch.requestPaused` enorme.

    Lo que no se pueda leer queda vacío (la petición se bloquea).
    """
    found = _HEAD_REQUEST_ID.search(head or "")
    request_id = found.group(1) if found is not None else None
    url = method = ""
    request = _HEAD_REQUEST.search(head or "")
    if request is not None:
        try:
            decoded = json.loads(request.group(1))
        except ValueError:
            decoded = ""
        if isinstance(decoded, str):
            url, method = decoded, request.group(2).upper()
    return request_id, url, method


# --- estado interno -----------------------------------------------------------


@dataclass(repr=False)
class _Session:
    session_id: str
    target_id: str
    type: str
    parent: str | None
    ready: asyncio.Future[bool]
    guarded: bool = False
    page_enabled: bool = False

    def __repr__(self) -> str:
        return f"_Session(type={self.type!r}, guarded={self.guarded})"


@dataclass(frozen=True, repr=False)
class _Ref:
    ref: str
    epoch: int
    tab_id: str
    nav_id: str
    backend_id: int
    role: str
    name: str
    frame_id: str = ""
    frame_loader: str = ""
    frame_session: str = ""
    frame_origin: str = ""

    def __repr__(self) -> str:
        return f"_Ref({self.ref!r}, role={self.role!r})"


@dataclass(frozen=True, repr=False)
class _Resolved:
    ref: _Ref
    session_id: str
    frame_id: str
    context_id: int
    object_id: str
    group: str
    frames: Any = None

    def __repr__(self) -> str:
        return f"_Resolved({self.ref.ref!r})"


def _ax_value(field: Any) -> str:
    if isinstance(field, dict):
        value = field.get("value")
        if value is not None:
            return str(value)
    return ""


def _ax_props(node: dict[str, Any]) -> dict[str, Any]:
    props: dict[str, Any] = {}
    for prop in node.get("properties") or ():
        if isinstance(prop, dict) and isinstance(prop.get("name"), str):
            value = prop.get("value")
            props[prop["name"]] = value.get("value") if isinstance(value, dict) else None
    return props


def _is_field(tag: str, attrs: dict[str, str]) -> bool:
    """¿Es un campo que guarda un valor? (input, textarea, select o contenteditable)."""
    if tag in ("input", "textarea", "select"):
        return True
    editable = attrs.get("contenteditable")
    return editable is not None and editable.strip().lower() != "false"


def _attrs(node: dict[str, Any]) -> dict[str, str]:
    flat = node.get("attributes") or []
    result: dict[str, str] = {}
    for i in range(0, len(flat) - 1, 2):
        key = str(flat[i]).lower()
        if key not in result:
            result[key] = str(flat[i + 1])
    return result


class ShokoBrowser:
    """Implementación de `ports.BrowserPort` sobre CDP (ver el docstring del módulo)."""

    def __init__(self, *, profile_dir: str, executable: str | None = None, headless: bool = False,
                 allow_loopback_submit: bool = True) -> None:
        if not isinstance(profile_dir, str) or not profile_dir.strip():
            raise HandsError("invalid_args", "falta el perfil dedicado")
        if executable is not None and not isinstance(executable, str):
            raise HandsError("invalid_args", "ejecutable inválido")
        self._profile_arg = profile_dir
        self._executable_arg = executable
        self._headless = bool(headless)
        self._allow_loopback = bool(allow_loopback_submit)
        self._allowed_origins: frozenset[str] = frozenset()
        self._profile: str | None = None
        self._conn: CdpConnection | None = None
        self._proc: subprocess.Popen[bytes] | None = None
        self._browser_pid: int | None = None
        # Handle (Windows) del navegador REUTILIZADO: fija su identidad (el pid
        # no se puede reutilizar mientras esté abierto) para terminarlo sin
        # riesgo de tocar otro proceso.
        self._browser_handle: int | None = None
        self._sessions: dict[str, _Session] = {}
        self._pages: dict[str, str] = {}  # target_id → session_id (páginas de primer nivel)
        self._page_attached: asyncio.Event | None = None
        self._current: str | None = None
        self._created_tabs: set[str] = set()
        self._refs: dict[str, _Ref] = {}
        self._epoch = 0
        self._worlds: dict[tuple[str, str, str], int] = {}
        self._blocked: collections.deque[tuple[int, dict[str, str]]] = collections.deque(maxlen=MAX_BLOCKED)
        self._blocked_seq = 0
        self._lock: asyncio.Lock | None = None
        self._close_lock: asyncio.Lock | None = None
        self._gen = 0  # sube con cada close(): un ensure() de una generación vieja no publica nada
        self._ensure_inner: asyncio.Future[PageInfo] | None = None
        self._lost_reason: str | None = None
        self._guard_failures: collections.deque[dict[str, Any]] = collections.deque(maxlen=MAX_GUARD_FAILURES)
        self._reaper: asyncio.Future[Any] | None = None
        self._redirects: dict[str, tuple[str, str | None]] | None = None
        self._force_attachment: str | None = None  # URL pedida a download() (etapa de respuesta)
        from asuna.hands.cdp.dialogs import Dialogs
        self._dialogs = Dialogs()

    def set_dialog_handler(self, handler) -> None:
        self._dialogs.handler = handler

    def dialog_is_open(self, dialog_id: str) -> bool:
        return self._dialogs.find(dialog_id) is not None

    async def wait_dialog_closed(self, dialog_id: str) -> None:
        await self._dialogs.wait_closed(dialog_id)

    async def wait_dialogs(self) -> None:
        await self._dialogs.wait()

    async def respond_dialog(self, dialog_id: str, *, accept: bool, text: str = "") -> bool:
        # No operation lock: the operation which opened this modal holds it.
        return await self._dialogs.respond(self._require_conn(), dialog_id, accept, text)

    def __repr__(self) -> str:
        connected = self._conn is not None and not self._conn.closed
        return f"ShokoBrowser(headless={self._headless}, connected={connected})"

    @property
    def pid(self) -> int | None:
        """PID del proceso principal del navegador PROPIO (dueño de sus ventanas):
        el núcleo lo usa para reconocer la ventana del navegador de Shoko entre
        las del escritorio. None sin navegador en marcha."""
        if self._browser_pid:
            return self._browser_pid
        proc = self._proc
        return proc.pid if proc is not None and proc.poll() is None else None

    # --- política de envíos ------------------------------------------------

    def set_submit_policy(self, allowed_origins: tuple[str, ...]) -> None:
        self._allowed_origins = normalize_submit_policy(allowed_origins)

    def blocked_submissions(self) -> tuple[dict[str, str], ...]:
        return tuple(dict(entry) for _, entry in self._blocked)

    def guard_failures(self) -> tuple[dict[str, Any], ...]:
        """Pérdidas del guardián: `{reason, browser_killed}` con códigos cerrados."""
        return tuple(dict(entry) for entry in self._guard_failures)

    def _blocked_since(self, mark: int) -> tuple[dict[str, str], ...]:
        return tuple(dict(entry) for seq, entry in self._blocked if seq > mark)

    def _record_blocked(self, url: str, method: str) -> None:
        self._blocked_seq += 1
        self._blocked.append((self._blocked_seq, _blocked_record(url, method)))

    # --- ciclo de vida -------------------------------------------------------

    def _op_lock(self) -> asyncio.Lock:
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    @contextlib.asynccontextmanager
    async def _reading(self) -> Any:
        """Candado de operación para lecturas puras: ningún fallo suyo pudo
        tener efecto, así que sale siempre con `attempted=False`."""
        async with self._op_lock():
            try:
                yield
            except HandsError as exc:
                raise _not_attempted(exc) from None

    async def ensure(self, *, visible: bool = True) -> PageInfo:
        _require_windows()
        gen = self._gen
        async with self._op_lock():
            if gen != self._gen:
                raise HandsError("stopped", "se pidió cerrar el navegador antes de prepararlo",
                                 detail={"reason": "closed"})
            # Tarea interna: close() la cancela sin cancelar a quien llamó.
            inner = asyncio.ensure_future(self._ensure_locked(visible))
            self._ensure_inner = inner
            try:
                page = await inner
            except asyncio.CancelledError:
                task = asyncio.current_task()
                if gen != self._gen and (task is None or not task.cancelling()):
                    raise HandsError("stopped", "close() detuvo la preparación del navegador",
                                     detail={"reason": "closed"}) from None
                raise
            except HandsError as exc:
                raise _not_attempted(exc) from None
            finally:
                if self._ensure_inner is inner:
                    self._ensure_inner = None
            if gen != self._gen:
                raise HandsError("stopped", "close() detuvo la preparación del navegador",
                                 detail={"reason": "closed"})
            return page

    async def _ensure_locked(self, visible: bool) -> PageInfo:
        await self._ensure_connected()
        tab = await self._ensure_page()
        await self._apply_visibility(tab, visible)
        return await self._page_info(tab)

    async def _ensure_connected(self) -> None:
        if self._conn is not None and not self._conn.closed:
            return
        await self._wait_reaper()
        self._conn = None
        self._set_browser_handle(None)
        self._reset_sessions()
        profile = await asyncio.to_thread(prepare_profile_dir, self._profile_arg)
        self._profile = profile
        if self._executable_arg is not None:
            executable = await asyncio.to_thread(validate_executable, self._executable_arg)
        else:
            executable = await asyncio.to_thread(discover_executable)
            if executable is None:
                raise HandsError("browser_unavailable", "no hay Edge ni Chrome instalados",
                                 detail={"reason": "no_browser"})
        conn = await self._try_reuse(profile)
        if conn is None:
            conn = await self._launch(profile, executable)
        elif self._proc is not None and self._proc.poll() is not None:
            self._proc = None  # un Popen viejo ya muerto no es el navegador reutilizado
        try:
            await self._setup_connection(conn)
        except BaseException:
            # Fail closed: un navegador propio con el guardián a medio armar no
            # se queda vivo, tampoco si la preparación se canceló. Primero se
            # termina (síncrono) y DESPUÉS se corta la conexión.
            self._conn = None
            self._kill_owned_now("setup_failed")
            conn.abort()
            try:
                await self._wait_reaper()
            finally:
                self._proc = None
                self._browser_pid = None
            raise
        self._lost_reason = None

    async def _try_reuse(self, profile: str) -> CdpConnection | None:
        port_file = os.path.join(profile, PORT_FILE)
        text = await asyncio.to_thread(_read_small_file, port_file)
        if text is None:
            return None
        try:
            port, path = parse_devtools_active_port(text)
        except HandsError:
            await asyncio.to_thread(_remove_quiet, port_file)
            return None
        try:
            conn = await CdpConnection.connect(f"ws://127.0.0.1:{port}{path}", timeout_s=CONNECT_TIMEOUT_S,
                                               max_message_bytes=CDP_MAX_MESSAGE_BYTES,
                                               skip_limit_bytes=CDP_SKIP_LIMIT_BYTES,
                                               default_timeout_s=CALL_TIMEOUT_S)
        except HandsError:
            # Nadie escucha ahí: DevToolsActivePort obsoleto de un cierre brusco.
            await asyncio.to_thread(_remove_quiet, port_file)
            return None
        try:
            await self._verify_ownership(conn, profile)
            pid = await self._browser_pid_of(conn)
            handle = await asyncio.to_thread(_win_open_browser_process, pid) \
                if pid is not None and os.name == "nt" else None
        except BaseException:
            with contextlib.suppress(Exception):
                await asyncio.shield(conn.close(timeout_s=1.0))
            raise
        self._browser_pid = pid
        self._set_browser_handle(handle)
        return conn

    def _set_browser_handle(self, handle: int | None) -> None:
        old, self._browser_handle = self._browser_handle, handle
        if old is not None and old != handle:
            with contextlib.suppress(Exception):
                _win_close(old)

    async def _launch(self, profile: str, executable: str) -> CdpConnection:
        port_file = os.path.join(profile, PORT_FILE)
        await asyncio.to_thread(_remove_quiet, port_file)
        launching = asyncio.ensure_future(
            asyncio.to_thread(_popen, build_launch_args(executable, profile, headless=self._headless)))
        try:
            proc = await asyncio.shield(launching)
        except asyncio.CancelledError:
            # El hilo termina CreateProcess aunque se cancele la espera: el
            # proceso que nazca se mata en cuanto exista (nunca queda huérfano).
            # Se espera (acotado) a que exista, para que close() no vuelva
            # mientras todavía nace un navegador.
            launching.add_done_callback(_kill_launched)
            await asyncio.wait({launching}, timeout=KILL_WAIT_S)
            raise
        self._proc = proc
        conn: CdpConnection | None = None
        try:
            text = await self._wait_port_file(proc, port_file)
            port, path = parse_devtools_active_port(text)
            conn = await CdpConnection.connect(f"ws://127.0.0.1:{port}{path}", timeout_s=CONNECT_TIMEOUT_S,
                                               max_message_bytes=CDP_MAX_MESSAGE_BYTES,
                                               skip_limit_bytes=CDP_SKIP_LIMIT_BYTES,
                                               default_timeout_s=CALL_TIMEOUT_S)
            await self._verify_ownership(conn, profile)
            self._browser_pid = await self._browser_pid_of(conn) or proc.pid
            return conn
        except BaseException:
            # Lanzamiento a medias (incluida la cancelación): se limpia lo propio.
            if conn is not None:
                conn.abort()
            with contextlib.suppress(Exception):
                proc.kill()
            with contextlib.suppress(Exception):
                await asyncio.shield(asyncio.to_thread(proc.wait, KILL_WAIT_S))
            self._proc = None
            self._browser_pid = None
            raise

    async def _wait_port_file(self, proc: subprocess.Popen[bytes], port_file: str) -> str:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + LAUNCH_TIMEOUT_S
        while True:
            if proc.poll() is not None:
                # Suele ser otro proceso con el mismo perfil (Chrome entrega la
                # ventana a esa instancia y sale sin abrir DevTools).
                raise HandsError("browser_unavailable", "el navegador terminó al arrancar",
                                 detail={"reason": "exited_at_launch"})
            text = await asyncio.to_thread(_read_small_file, port_file)
            if text is not None and len(text.splitlines()) >= 2:
                return text
            if loop.time() > deadline:
                raise HandsError("timeout", "el navegador no abrió DevTools a tiempo",
                                 detail={"reason": "launch"})
            await asyncio.sleep(0.05)

    async def _verify_ownership(self, conn: CdpConnection, profile: str) -> None:
        try:
            result = await conn.call("Browser.getBrowserCommandLine", timeout_s=5.0)
        except HandsError:
            raise HandsError("policy_denied", "no se pudo comprobar que el navegador es el de Shoko",
                             detail={"reason": "unverifiable"}) from None
        args = result.get("arguments")
        dirs = [a.split("=", 1)[1] for a in args if isinstance(a, str) and a.startswith("--user-data-dir=")] \
            if isinstance(args, list) else []
        if len(dirs) != 1 or not _same_path(dirs[0], profile):
            raise HandsError("policy_denied", "el endpoint no pertenece al perfil de Shoko",
                             detail={"reason": "foreign_profile"})

    async def _browser_pid_of(self, conn: CdpConnection) -> int | None:
        try:
            info = await conn.call("SystemInfo.getProcessInfo", timeout_s=5.0)
        except HandsError:
            return None
        for process in info.get("processInfo") or ():
            if isinstance(process, dict) and process.get("type") == "browser":
                pid = process.get("id")
                if isinstance(pid, int) and pid > 0:
                    return pid
        return None

    async def _setup_connection(self, conn: CdpConnection) -> None:
        self._conn = conn
        self._page_attached = asyncio.Event()
        conn.on_lost(lambda reason: self._on_conn_lost(conn, reason))
        conn.on_close(lambda: self._on_conn_closed(conn))
        conn.on("Target.attachedToTarget", self._on_attached)
        conn.on("Target.detachedFromTarget", self._on_detached)
        conn.on("Fetch.requestPaused", self._on_request_paused)
        conn.on("Page.javascriptDialogOpening", self._on_dialog)
        conn.on("Page.javascriptDialogClosed", self._on_dialog_closed)
        conn.on(OVERSIZED_EVENT, self._on_oversized)
        await conn.call("Browser.setDownloadBehavior", {"behavior": "deny"})
        # Páginas y workers de servicio/compartidos (los de extensiones del
        # navegador no se tocan). Las páginas existentes se adjuntan aquí mismo.
        await conn.call("Target.setAutoAttach", {
            "autoAttach": True, "waitForDebuggerOnStart": True, "flatten": True,
            "filter": [{"type": "page"}, {"type": "service_worker"}, {"type": "shared_worker"}],
        })

    def _reset_sessions(self) -> None:
        self._dialogs.reset()
        self._sessions.clear()
        self._pages.clear()
        self._worlds.clear()
        self._current = None

    def _on_conn_closed(self, conn: CdpConnection) -> None:
        # Solo si es la conexión vigente: una vieja no borra el estado nuevo.
        if self._conn is conn or self._conn is None:
            self._reset_sessions()

    def _on_conn_lost(self, conn: CdpConnection, reason: str) -> None:
        """La conexión vigente se perdió sin que Shoko la cerrara: el guardián
        de envíos y la denegación de descargas ya no existen. Fail closed: el
        navegador propio se termina en el acto (síncrono, sin esperar)."""
        if self._conn is not conn:
            return  # conexión vieja o cerrada a propósito (detach/close)
        self._lost_reason = reason
        self._kill_owned_now(reason)

    def _kill_owned_now(self, reason: str) -> bool:
        """Termina YA el navegador propio y agenda en un hilo el barrido de su
        árbol y la espera. Solo toca el proceso que Shoko lanzó (handle de
        `Popen`) o el del perfil verificado (handle tomado al reutilizarlo);
        nunca abre un pid suelto. Devuelve si quedó terminado."""
        proc = self._proc
        handle, self._browser_handle = self._browser_handle, None
        if proc is not None and proc.poll() is not None and handle is not None:
            proc = None  # Popen viejo ya muerto: el vigente es el reutilizado (handle)
        pid = proc.pid if proc is not None else self._browser_pid
        killed = False
        try:
            if proc is not None:
                if os.name == "nt" and handle is None:
                    # Su pid está reservado por el handle de Popen: abrirlo es seguro.
                    handle = _win_open_browser_process(proc.pid)
                if proc.poll() is None:
                    proc.kill()
                killed = True
            elif handle is not None:
                killed = _win_terminate(handle) or _win_wait(handle, 0)
        except Exception as exc:  # noqa: BLE001 - nunca revienta el lector
            logger.debug("manos-cdp: no se pudo terminar el navegador (%s)", type(exc).__name__)
        self._guard_failures.append({"reason": reason, "browser_killed": killed})
        logger.warning("manos-cdp: sin guardián (%s); navegador propio terminado=%s", reason, killed)
        port_file = os.path.join(self._profile, PORT_FILE) if self._profile else None
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if pid is not None and (handle is not None or proc is not None) and loop is not None:
            self._reaper = loop.run_in_executor(None, _reap_owned, pid, handle, proc, port_file)
        elif handle is not None:
            with contextlib.suppress(Exception):
                _win_close(handle)
        elif not killed and loop is not None and self._profile is not None:
            # Reutilizado sin handle (el navegador no dio su pid): se reconecta
            # por su DevToolsActivePort, con la misma verificación de dueño, y
            # se cierra. Hasta entonces no hay acción posible (guard_lost).
            self._reaper = loop.create_task(self._close_by_port(self._profile))
        return killed

    async def _close_by_port(self, profile: str) -> None:
        conn: CdpConnection | None = None
        try:
            conn = await self._try_reuse(profile)
            if conn is not None:
                handle, self._browser_handle = self._browser_handle, None
                with contextlib.suppress(HandsError):
                    await conn.call("Browser.close", timeout_s=5.0)
                if handle is not None:
                    if not await asyncio.to_thread(_win_wait, handle, CLOSE_WAIT_S):
                        await asyncio.to_thread(_win_terminate, handle)
                    _win_close(handle)
        except Exception as exc:  # noqa: BLE001 - limpieza de fondo
            logger.debug("manos-cdp: cierre de emergencia falló con %s", type(exc).__name__)
        finally:
            if conn is not None:
                conn.abort()

    async def _wait_reaper(self) -> None:
        """Espera (acotado) a que termine el barrido de un navegador terminado."""
        reaper = self._reaper
        if reaper is None:
            return
        if not reaper.done():
            await asyncio.wait({reaper}, timeout=KILL_WAIT_S + 2.0)
        if reaper.done():
            if self._reaper is reaper:
                self._reaper = None
            if not reaper.cancelled():
                reaper.exception()  # recuperada: sin avisos

    async def _ensure_page(self) -> str:
        conn = self._require_conn()
        if self._current is None or self._current not in self._pages:
            self._current = None
            if not self._pages:
                # Si hay páginas existentes, sus eventos ya llegaron antes de la
                # respuesta de setAutoAttach; si no, se crea una en blanco.
                created = await conn.call("Target.createTarget", {"url": "about:blank"})
                target_id = created.get("targetId")
                if not isinstance(target_id, str):
                    raise HandsError("browser_unavailable", detail={"reason": "create_target"})
                await self._wait_page_attached(target_id)
                self._current = target_id
            else:
                self._current = next(iter(self._pages))
        target_id = self._current
        await self._ready_session(self._pages[target_id])
        await self._enable_page(self._pages[target_id])
        return target_id

    async def _wait_page_attached(self, target_id: str) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + SETUP_TIMEOUT_S
        while target_id not in self._pages:
            event = self._page_attached
            if event is None or loop.time() > deadline:
                raise HandsError("timeout", "la pestaña nueva no se adjuntó a tiempo",
                                 detail={"reason": "attach"})
            event.clear()
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(max(0.05, deadline - loop.time())):
                    await event.wait()

    async def _ready_session(self, session_id: str) -> None:
        session = self._sessions.get(session_id)
        if session is None:
            raise HandsError("target_gone", "la pestaña ya no existe", detail={"reason": "tab_gone"})
        try:
            async with asyncio.timeout(SETUP_TIMEOUT_S):
                guarded = await asyncio.shield(session.ready)
        except TimeoutError:
            raise HandsError("timeout", "el guardián de envíos no quedó armado a tiempo",
                             detail={"reason": "guard_setup"}) from None
        if not guarded:
            raise HandsError("browser_unavailable", "sin guardián de envíos no se actúa",
                             detail={"reason": "guard_failed"})

    async def _enable_page(self, session_id: str) -> None:
        session = self._sessions.get(session_id)
        if session is None:
            raise HandsError("target_gone", "la pestaña ya no existe", detail={"reason": "tab_gone"})
        if session.page_enabled:
            return
        conn = self._require_conn()
        await conn.call("Page.enable", session_id=session_id)
        await conn.call("Page.setLifecycleEventsEnabled", {"enabled": True}, session_id=session_id)
        await conn.call("DOM.enable", session_id=session_id)
        await conn.call("Accessibility.enable", session_id=session_id)
        # Sin foco del sistema: la página cree tener el foco y no se roba la
        # ventana activa del usuario.
        with contextlib.suppress(HandsError):
            await conn.call("Emulation.setFocusEmulationEnabled", {"enabled": True}, session_id=session_id)
        session.page_enabled = True

    async def _apply_visibility(self, target_id: str, visible: bool) -> None:
        if self._headless:
            return
        conn = self._require_conn()
        try:
            window = await conn.call("Browser.getWindowForTarget", {"targetId": target_id})
            window_id = window.get("windowId")
            state = (window.get("bounds") or {}).get("windowState")
            if visible and state == "minimized":
                await conn.call("Browser.setWindowBounds",
                                {"windowId": window_id, "bounds": {"windowState": "normal"}})
            elif not visible and state != "minimized":
                await conn.call("Browser.setWindowBounds",
                                {"windowId": window_id, "bounds": {"windowState": "minimized"}})
        except HandsError as exc:
            logger.debug("manos-cdp: visibilidad no aplicada (%s)", exc.code)

    async def detach(self) -> None:
        """Desconecta CDP y deja el navegador abierto (se reutiliza después)."""
        conn, self._conn = self._conn, None
        self._reset_sessions()
        self._set_browser_handle(None)
        if conn is not None:
            await conn.close(timeout_s=2.0)

    async def close(self) -> None:
        """Cierra el navegador propio: `Browser.close`, espera acotada y, si no
        sale, lo termina. Solo actúa sobre el proceso del perfil verificado.

        Gana a un `ensure()` en curso: lo cancela, espera (acotado) a que limpie
        lo que lanzó y después cierra lo que haya quedado. Dos `close()` a la
        vez se serializan."""
        self._gen += 1
        if self._close_lock is None:
            self._close_lock = asyncio.Lock()
        async with self._close_lock:
            inner = self._ensure_inner
            if inner is not None and not inner.done():
                inner.cancel()
                await asyncio.wait({inner}, timeout=ENSURE_STOP_WAIT_S)
            await self._close_now()

    async def _close_now(self) -> None:
        await self._wait_reaper()
        conn, self._conn = self._conn, None
        self._reset_sessions()
        proc = self._proc
        handle, self._browser_handle = self._browser_handle, None
        try:
            if (conn is None or conn.closed) and os.name == "nt":
                conn = None
                profile = self._profile or self._profile_arg
                if await asyncio.to_thread(_is_marked_profile, profile):
                    with contextlib.suppress(HandsError):
                        conn = await self._try_reuse(os.path.abspath(profile))
                    reused, self._browser_handle = self._browser_handle, None
                    if reused is not None:
                        if handle is not None and handle != reused:
                            with contextlib.suppress(Exception):
                                _win_close(handle)
                        handle = reused
            if conn is not None:
                with contextlib.suppress(HandsError):
                    await conn.call("Browser.close", timeout_s=5.0)
                await conn.close(timeout_s=2.0)
            exited = False
            if proc is not None:
                exited = await self._wait_proc(proc, CLOSE_WAIT_S)
                if not exited:
                    with contextlib.suppress(Exception):
                        proc.kill()
                    exited = await self._wait_proc(proc, KILL_WAIT_S)
            elif handle is not None:
                exited = await asyncio.to_thread(_win_wait, handle, CLOSE_WAIT_S)
                if not exited:
                    await asyncio.to_thread(_win_terminate, handle)
                    exited = await asyncio.to_thread(_win_wait, handle, KILL_WAIT_S)
            profile = self._profile
            if exited and profile is not None:
                # Edge deja el archivo tras salir: se borra para no apuntar a
                # un puerto que otro proceso podría ocupar después.
                await asyncio.to_thread(_remove_quiet, os.path.join(profile, PORT_FILE))
        except asyncio.CancelledError:
            if proc is not None and proc.poll() is None:
                with contextlib.suppress(Exception):
                    proc.kill()
            elif handle is not None:
                with contextlib.suppress(Exception):
                    _win_terminate(handle)
            raise
        finally:
            if handle is not None:
                with contextlib.suppress(Exception):
                    _win_close(handle)
            if conn is not None and not conn.closed:
                conn.abort()
            self._proc = None
            self._browser_pid = None
            self._lost_reason = None

    @staticmethod
    async def _wait_proc(proc: subprocess.Popen[bytes], timeout_s: float) -> bool:
        try:
            await asyncio.to_thread(proc.wait, timeout_s)
        except subprocess.TimeoutExpired:
            return False
        return True

    # --- eventos del navegador ---------------------------------------------

    def _on_attached(self, params: dict[str, Any], parent_sid: str | None) -> Any:
        session_id = params.get("sessionId")
        info = params.get("targetInfo") if isinstance(params.get("targetInfo"), dict) else {}
        target_id = info.get("targetId")
        target_type = str(info.get("type") or "")
        if not isinstance(session_id, str) or not isinstance(target_id, str):
            return None
        session = _Session(session_id, target_id, target_type, parent_sid,
                           asyncio.get_running_loop().create_future())
        self._sessions[session_id] = session
        if target_type == "page" and parent_sid is None:
            self._pages[target_id] = session_id
            if self._page_attached is not None:
                self._page_attached.set()
        return self._setup_session(session, bool(params.get("waitingForDebugger")), str(info.get("url") or ""))

    async def _setup_session(self, session: _Session, waiting: bool, url: str) -> None:
        conn = self._conn
        guarded = False
        try:
            if conn is None:
                return
            sid = session.session_id
            if session.type in ("page", "iframe"):
                await conn.call("Fetch.enable", {"patterns": [{"urlPattern": "*", "requestStage": "Request"}]},
                                session_id=sid, timeout_s=SETUP_TIMEOUT_S)
                # El auto-attach anidado (iframes fuera de proceso y workers) es
                # parte del guardián: si falla, el objetivo se queda pausado.
                await conn.call("Target.setAutoAttach",
                                {"autoAttach": True, "waitForDebuggerOnStart": True, "flatten": True},
                                session_id=sid, timeout_s=SETUP_TIMEOUT_S)
                guarded = True
                await self._prepare_target(conn, session, waiting)
            elif session.type in _WORKER_TYPES:
                scheme = urlsplit(url).scheme.lower() if url else ""
                if scheme in ("http", "https"):
                    await conn.call("Fetch.enable",
                                    {"patterns": [{"urlPattern": "*", "requestStage": "Request"}]},
                                    session_id=sid, timeout_s=SETUP_TIMEOUT_S)
                guarded = True
            else:
                # Workers dedicados y demás: pasan por el Fetch de su página.
                guarded = True
        except HandsError as exc:
            logger.debug("manos-cdp: guardián no armado en %s (%s)", session.type, exc.code)
        finally:
            session.guarded = guarded
            # Fail closed: una página/iframe sin guardián se queda pausada.
            if waiting and conn is not None and (guarded or session.type not in ("page", "iframe")):
                with contextlib.suppress(HandsError):
                    await conn.call("Runtime.runIfWaitingForDebugger", session_id=session.session_id,
                                    timeout_s=5.0)
            if not session.ready.done():
                session.ready.set_result(guarded)

    async def _prepare_target(self, conn: CdpConnection, session: _Session, waiting: bool) -> None:
        """Antes de reanudar una pestaña, ventana emergente o iframe: `Page`
        habilitado (sin él, un `alert()` no se ve ni se descarta y bloquea el
        proceso que comparte con la pestaña principal) y, en páginas, el vigía
        de Manos en el mundo aislado (así corre antes que la página)."""
        sid = session.session_id
        try:
            await conn.call("Page.enable", session_id=sid, timeout_s=SETUP_TIMEOUT_S)
        except HandsError as exc:
            logger.debug("manos-cdp: Page no habilitado en %s (%s)", session.type, exc.code)
            return
        if not waiting and self._dialogs.handler is None:
            # Un objetivo que ya corría pudo abrir un diálogo antes de adjuntarse.
            with contextlib.suppress(HandsError):
                await conn.call("Page.handleJavaScriptDialog", {"accept": False}, session_id=sid, timeout_s=2.0)
        if session.type == "page":
            with contextlib.suppress(HandsError):
                await conn.call("Page.addScriptToEvaluateOnNewDocument",
                                {"source": _MONITOR_JS, "worldName": _WORLD_NAME, "runImmediately": True},
                                session_id=sid, timeout_s=SETUP_TIMEOUT_S)

    def _on_detached(self, params: dict[str, Any], _parent_sid: str | None) -> None:
        session_id = params.get("sessionId")
        if not isinstance(session_id, str):
            return
        if self._conn is not None:
            self._dialogs.closed(self._conn, None, session_id)
        session = self._sessions.pop(session_id, None)
        if session is None:
            return
        if not session.ready.done():
            session.ready.set_result(False)
        if self._pages.get(session.target_id) == session_id:
            del self._pages[session.target_id]
            if self._current == session.target_id:
                self._current = None
        for key in [k for k in self._worlds if k[0] == session_id]:
            del self._worlds[key]

    def _on_request_paused(self, params: dict[str, Any], session_id: str | None) -> Any:
        request_id = params.get("requestId")
        if not isinstance(request_id, str):
            return None
        request = params.get("request") if isinstance(params.get("request"), dict) else {}
        url = str(request.get("url") or "")
        method = str(request.get("method") or "")
        if "responseStatusCode" in params or "responseErrorReason" in params:
            # Etapa de respuesta (solo existe durante download()): la petición ya
            # pasó por el guardián en la etapa de petición.
            return self._on_response_paused(params, session_id, request_id, url, method)
        watch = self._redirects
        if watch is not None and len(watch) < MAX_REDIRECT_WATCH:
            # Durante download(): cadena de redirecciones para reconocer la descarga pedida.
            parent = params.get("redirectedRequestId")
            watch[request_id] = (url, parent if isinstance(parent, str) else None)
        try:
            allowed = submission_allowed(url, method, allow_loopback=self._allow_loopback,
                                         allowed_origins=self._allowed_origins)
        except Exception:  # noqa: BLE001 - ante un fallo, se bloquea
            allowed = False
        if allowed:
            return self._resolve_paused(session_id, "Fetch.continueRequest", {"requestId": request_id})
        self._record_blocked(url, method)
        return self._resolve_paused(session_id, "Fetch.failRequest",
                                    {"requestId": request_id, "errorReason": "BlockedByClient"})

    async def _resolve_paused(self, session_id: str | None, method: str, params: dict[str, Any]) -> bool:
        conn = self._conn
        if conn is None:
            return False
        for _attempt in range(2):
            try:
                await conn.call(method, params, session_id=session_id, timeout_s=5.0)
                return True
            except HandsError as exc:
                if exc.code != "timeout":
                    return False
        logger.debug("manos-cdp: petición pausada sin resolver (%s)", method)
        return False

    def _on_response_paused(self, params: dict[str, Any], session_id: str | None, request_id: str,
                            url: str, method: str) -> Any:
        """Respuesta de un documento durante download(): si es la pedida (misma
        URL o una redirección suya) y es un 2xx, se marca como descarga
        (`Content-Disposition: attachment`) para que un PDF, una imagen, texto o
        JSON no se abran en el visor del navegador. Todo lo demás sigue tal cual.
        Nunca queda pausada."""
        wanted = self._force_attachment
        status = params.get("responseStatusCode")
        headers = None
        if (wanted is not None and "responseErrorReason" not in params and isinstance(status, int)
                and 200 <= status < 300 and method.upper() == "GET"
                and download_url_matches(wanted, url, self._redirects)):
            headers = attachment_headers(params.get("responseHeaders"))
        return self._continue_response(session_id, request_id, status, params.get("responseStatusText"), headers)

    async def _continue_response(self, session_id: str | None, request_id: str, status: Any, phrase: Any,
                                 headers: list[dict[str, str]] | None) -> None:
        params: dict[str, Any] = {"requestId": request_id}
        if headers is not None:
            # Al cambiar cabeceras, CDP exige el código (y la frase) de nuevo.
            params.update({"responseCode": int(status), "responseHeaders": headers})
            if isinstance(phrase, str) and phrase:
                params["responsePhrase"] = phrase
        if await self._resolve_paused(session_id, "Fetch.continueResponse", params):
            return
        # Sin continueResponse (o si rechazó las cabeceras): sigue tal cual.
        await self._resolve_paused(session_id, "Fetch.continueRequest", {"requestId": request_id})

    async def _set_response_stage(self, conn: CdpConnection, session_id: str, enabled: bool) -> bool:
        """Añade (o quita) la etapa de respuesta de documentos al Fetch de la
        pestaña. La etapa de petición del guardián va SIEMPRE en la lista."""
        patterns: list[dict[str, str]] = [{"urlPattern": "*", "requestStage": "Request"}]
        if enabled:
            patterns.append({"urlPattern": "*", "resourceType": "Document", "requestStage": "Response"})
        try:
            await conn.call("Fetch.enable", {"patterns": patterns}, session_id=session_id,
                            timeout_s=SETUP_TIMEOUT_S)
        except HandsError as exc:
            logger.debug("manos-cdp: etapa de respuesta sin cambiar (%s)", exc.code)
            return False
        return True

    def _on_oversized(self, params: dict[str, Any], session_id: str | None) -> Any:
        """Evento CDP descartado por tamaño (la conexión sigue viva)."""
        method = params.get("method")
        head = params.get("head") if isinstance(params.get("head"), str) else ""
        if method == "Fetch.requestPaused":
            return self._on_oversized_request(head, session_id)
        if method == "Page.javascriptDialogOpening":
            return self._on_dialog({}, session_id)
        logger.debug("manos-cdp: evento enorme descartado (%s)", method if isinstance(method, str) else "?")
        return None

    def _on_oversized_request(self, head: str, session_id: str | None) -> Any:
        """Petición pausada cuyo evento no cupo (típicamente un POST enorme):
        se deja pasar solo si su URL y método, leídos de la cabeza, están
        autorizados; si no, se falla. Sin `requestId` se queda PAUSADA (no sale)."""
        request_id, url, method = parse_oversized_request(head)
        try:
            allowed = bool(url) and bool(method) and submission_allowed(
                url, method, allow_loopback=self._allow_loopback, allowed_origins=self._allowed_origins)
        except Exception:  # noqa: BLE001
            allowed = False
        if not allowed:
            self._record_blocked(url, method)
        if request_id is None:
            logger.debug("manos-cdp: petición enorme sin requestId: queda pausada")
            return None
        if allowed:
            return self._resolve_paused_any(session_id, "Fetch.continueRequest", {"requestId": request_id})
        return self._resolve_paused_any(session_id, "Fetch.failRequest",
                                        {"requestId": request_id, "errorReason": "BlockedByClient"})

    async def _resolve_paused_any(self, session_id: str | None, method: str, params: dict[str, Any]) -> None:
        """Como `_resolve_paused`; sin sesión conocida prueba en cada sesión
        adjunta (un `requestId` ajeno a la sesión solo da error)."""
        if session_id is not None:
            await self._resolve_paused(session_id, method, params)
            return
        for sid in list(self._sessions):
            if await self._resolve_paused(sid, method, params):
                return

    def _on_dialog(self, params: dict[str, Any], session_id: str | None) -> Any:
        conn = self._conn
        if conn is None or session_id is None:
            return None

        session = self._sessions.get(session_id)
        seen = set()
        while session is not None and session.parent and session.parent not in seen:
            seen.add(session.parent)
            session = self._sessions.get(session.parent)
        target = session.target_id if session is not None and session.target_id in self._pages else None
        return self._dialogs.opened(conn, params, session_id, target)

    def _on_dialog_closed(self, params: dict[str, Any], session_id: str | None) -> None:
        if self._conn is not None and session_id is not None:
            self._dialogs.closed(self._conn, params, session_id)

    # --- utilidades de página -------------------------------------------------

    def _require_conn(self) -> CdpConnection:
        conn = self._conn
        if conn is None or conn.closed:
            reason = "guard_lost" if self._lost_reason is not None else "not_connected"
            raise HandsError("browser_unavailable", "el navegador de Shoko no está conectado",
                             detail={"reason": reason})
        return conn

    def _tab_session(self, tab_id: str | None) -> tuple[str, str]:
        self._require_conn()
        target_id = self._current if tab_id is None else tab_id
        if target_id is None:
            raise HandsError("browser_unavailable", "no hay pestaña activa", detail={"reason": "no_tab"})
        session_id = self._pages.get(target_id)
        if session_id is None:
            code = "target_gone" if tab_id is None else "not_found"
            raise HandsError(code, "la pestaña no existe", detail={"reason": "tab_gone"})
        return target_id, session_id

    async def _page(self, tab_id: str | None) -> tuple[str, str]:
        target_id, session_id = self._tab_session(tab_id)
        await self._ready_session(session_id)
        await self._enable_page(session_id)
        return target_id, session_id

    async def _main_frame(self, session_id: str) -> tuple[str, str, str]:
        tree = await self._require_conn().call("Page.getFrameTree", session_id=session_id)
        frame = (tree.get("frameTree") or {}).get("frame") or {}
        frame_id, loader = frame.get("id"), frame.get("loaderId")
        if not isinstance(frame_id, str) or not isinstance(loader, str):
            raise HandsError("internal", "árbol de marcos inesperado", detail={"reason": "frame_tree"})
        url = str(frame.get("url") or "") + str(frame.get("urlFragment") or "")
        return frame_id, loader, url

    async def _page_info(self, target_id: str) -> PageInfo:
        conn = self._require_conn()
        session_id = self._pages.get(target_id)
        if session_id is None:
            raise HandsError("target_gone", "la pestaña ya no existe", detail={"reason": "tab_gone"})
        _frame_id, loader, url = await self._main_frame(session_id)
        title = ""
        with contextlib.suppress(HandsError):
            info = await conn.call("Target.getTargetInfo", {"targetId": target_id})
            title = str((info.get("targetInfo") or {}).get("title") or "")
        return PageInfo(tab_id=target_id, url=url, title=title, nav_id=loader)

    async def _world(self, session_id: str, frame_id: str, loader: str) -> int:
        key = (session_id, frame_id, loader)
        context = self._worlds.get(key)
        if context is not None:
            return context
        result = await self._require_conn().call(
            "Page.createIsolatedWorld",
            {"frameId": frame_id, "worldName": _WORLD_NAME, "grantUniveralAccess": False},
            session_id=session_id)
        context = result.get("executionContextId")
        if not isinstance(context, int):
            raise HandsError("internal", "sin contexto aislado", detail={"reason": "world"})
        for stale in [k for k in self._worlds if k[:2] == (session_id, frame_id)]:
            del self._worlds[stale]
        self._worlds[key] = context
        return context

    async def _resolve_backend(self, session_id: str, backend_id: int, context: int, group: str) -> str:
        try:
            result = await self._require_conn().call(
                "DOM.resolveNode",
                {"backendNodeId": backend_id, "executionContextId": context, "objectGroup": group},
                session_id=session_id)
        except HandsError as exc:
            if exc.code == "internal" and exc.detail.get("cdp_kind") == "invalid_params":
                raise HandsError("target_gone", "el elemento ya no existe",
                                 detail={"reason": "resolve"}) from None
            raise
        object_id = (result.get("object") or {}).get("objectId")
        if not isinstance(object_id, str):
            raise HandsError("target_gone", "el elemento ya no existe", detail={"reason": "resolve"})
        return object_id

    async def _call_fn(self, session_id: str, object_id: str, declaration: str, *args: Any) -> Any:
        arguments = [arg if isinstance(arg, dict) and "objectId" in arg else {"value": arg} for arg in args]
        result = await self._require_conn().call(
            "Runtime.callFunctionOn",
            {"functionDeclaration": declaration, "objectId": object_id, "arguments": arguments,
             "returnByValue": True, "silent": True, "awaitPromise": False},
            session_id=session_id)
        if "exceptionDetails" in result:
            raise HandsError("internal", "el script de Manos falló", detail={"reason": "script_exception"})
        return (result.get("result") or {}).get("value")

    async def _eval(self, session_id: str, context: int, expression: str, *, by_value: bool = True) -> dict[str, Any]:
        result = await self._require_conn().call(
            "Runtime.evaluate",
            {"expression": expression, "contextId": context, "returnByValue": by_value, "silent": True,
             "awaitPromise": False, "objectGroup": "shoko-eval"},
            session_id=session_id)
        if "exceptionDetails" in result:
            raise HandsError("internal", "el script de Manos falló", detail={"reason": "script_exception"})
        return result.get("result") or {}

    def _release(self, session_id: str, group: str) -> None:
        conn = self._conn
        if conn is None or conn.closed:
            return

        async def release() -> None:
            with contextlib.suppress(HandsError):
                await conn.call("Runtime.releaseObjectGroup", {"objectGroup": group},
                                session_id=session_id, timeout_s=5.0)

        conn.spawn(release())

    async def _ax_identity(self, session_id: str, backend_id: int) -> tuple[str, str]:
        result = await self._require_conn().call(
            "Accessibility.getPartialAXTree", {"backendNodeId": backend_id, "fetchRelatives": False},
            session_id=session_id)
        for node in result.get("nodes") or ():
            if isinstance(node, dict) and node.get("backendDOMNodeId") == backend_id:
                if node.get("ignored"):
                    return "", ""
                return _ax_value(node.get("role")), _ax_value(node.get("name"))
        return "", ""

    async def _revalidate(self, ref: str) -> _Resolved:
        """Revalidación previa a TODO efecto: navegación, existencia, conexión,
        rol y nombre accesibles."""
        self._require_conn()
        if not isinstance(ref, str) or not ref:
            raise HandsError("invalid_args", "ref inválida")
        info = self._refs.get(ref)
        if info is None:
            raise HandsError("not_found", "ref desconocida o caducada", detail={"reason": "unknown_ref"})
        _target_id, session_id = await self._page(info.tab_id)
        frame_id, loader, _url = await self._main_frame(session_id)
        if loader != info.nav_id:
            raise HandsError("navigation_changed", "la página navegó desde la observación")
        frames = None
        if info.frame_id:
            from asuna.hands.cdp.frames import checked
            frames, frame = await checked(self, info)
            session_id, frame_id, loader = frame.sid, frame.id, frame.loader
        context = await self._world(session_id, frame_id, loader)
        group = f"shoko-{uuid.uuid4().hex[:12]}"
        try:
            object_id = await self._resolve_backend(session_id, info.backend_id, context, group)
            if await self._call_fn(session_id, object_id, _FN_IS_CONNECTED) is not True:
                raise HandsError("target_gone", "el elemento ya no está en la página",
                                 detail={"reason": "detached"})
            role, name = await self._ax_identity(session_id, info.backend_id)
        except BaseException:
            self._release(session_id, group)
            raise
        if role != info.role or name != info.name:
            self._release(session_id, group)
            raise HandsError("target_changed", "el elemento cambió de rol o nombre")
        return _Resolved(info, session_id, frame_id, context, object_id, group, frames)

    async def _check_document(self, resolved: _Resolved) -> str:
        if resolved.ref.frame_id:
            from asuna.hands.cdp.frames import checked
            frames, _frame = await checked(self, resolved.ref)
            return frames.root.loader
        _frame, loader, _url = await self._main_frame(resolved.session_id)
        if loader != resolved.ref.nav_id:
            raise HandsError("navigation_changed", "la página navegó desde la observación")
        return loader

    def _nav_stream(self, session_id: str) -> EventStream:
        return self._require_conn().stream(
            ("Page.frameStartedLoading", "Page.frameNavigated", "Page.frameStoppedLoading",
             "Page.loadEventFired"), session_id=session_id)

    async def _observe_navigation(self, stream: EventStream, frame_id: str, *,
                                  grace_s: float = NAV_GRACE_S, total_s: float = NAV_WAIT_S) -> None:
        """Espera una navegación provocada por la acción: si no empieza en
        `grace_s`, no la hay; si empieza, se espera hasta `total_s` a que cargue."""
        loop = asyncio.get_running_loop()
        start = loop.time()
        started = committed = False
        while True:
            limit = start + (total_s if started else grace_s)
            remaining = limit - loop.time()
            if remaining <= 0:
                return
            try:
                event = await stream.next(timeout_s=remaining)
            except HandsError as exc:
                if exc.code == "timeout":
                    return
                raise
            params = event.params
            if event.name == "Page.frameStartedLoading" and params.get("frameId") == frame_id:
                started = True
            elif event.name == "Page.frameNavigated":
                frame = params.get("frame") or {}
                if frame.get("id") == frame_id:
                    started = committed = True
            elif event.name == "Page.loadEventFired" and committed:
                return
            elif event.name == "Page.frameStoppedLoading" and params.get("frameId") == frame_id and started:
                return

    async def _finish(self, target_id: str, before_loader: str, mark: int, *,
                      value: str | None = None) -> WebActionResult:
        page = await self._page_info(target_id)
        blocked = self._blocked_since(mark)
        navigated = page.nav_id != before_loader
        if blocked and page.url.startswith("chrome-error://"):
            # La «navegación» fue a la página de error del envío bloqueado: no
            # es un resultado del sitio.
            navigated = False
        return WebActionResult(page=page, navigated=navigated, value=value, blocked_submissions=blocked,
                               submission_blocked=bool(blocked))

    async def _finish_element(self, resolved: _Resolved, loader: str, mark: int, *,
                              value: str | None = None) -> WebActionResult:
        result = await self._finish(resolved.ref.tab_id, loader, mark, **({"value": value} if value is not None else {}))
        if resolved.ref.frame_id and not result.navigated and not result.submission_blocked:
            from asuna.hands.cdp.frames import inventory
            frames = await inventory(self, self._pages[resolved.ref.tab_id])
            frame = frames.get(resolved.ref.frame_id)
            if frame is None or (frame.loader, frame.sid) != (resolved.ref.frame_loader, resolved.ref.frame_session):
                return WebActionResult(page=result.page, navigated=True, value=result.value,
                    blocked_submissions=result.blocked_submissions, submission_blocked=result.submission_blocked)
        return result

    async def _describe(self, session_id: str, *, backend_id: int | None = None,
                        object_id: str | None = None) -> dict[str, Any]:
        params: dict[str, Any] = {"backendNodeId": backend_id} if backend_id is not None else {"objectId": object_id}
        result = await self._require_conn().call("DOM.describeNode", params, session_id=session_id)
        node = result.get("node")
        if not isinstance(node, dict):
            raise HandsError("target_gone", "el elemento ya no existe", detail={"reason": "describe"})
        return node

    async def _deep_focus(self, sid: str, context: int, group: str) -> tuple[str | None, dict[str, Any] | None]:
        """Elemento con foco PROFUNDO del marco principal, resuelto por CDP.

        Parte de `document.activeElement` (mundo aislado) y baja por cada
        shadow root —abierta O CERRADA— que CDP describe (`DOM.describeNode`
        la da aunque el JS no pueda verla) hasta el elemento real. Devuelve
        `(objectId, nodo)`; con el foco en un `<iframe>` devuelve ese nodo.
        """
        conn = self._require_conn()
        result = await conn.call("Runtime.evaluate", {
            "expression": "document.activeElement", "contextId": context, "returnByValue": False,
            "silent": True, "objectGroup": group}, session_id=sid)
        object_id = (result.get("result") or {}).get("objectId")
        for _level in range(32):
            if not isinstance(object_id, str):
                return None, None
            node = await self._describe(sid, object_id=object_id)
            if str(node.get("nodeName") or "").lower() in ("iframe", "frame"):
                return object_id, node
            roots = [r for r in node.get("shadowRoots") or ()
                     if isinstance(r, dict) and r.get("shadowRootType") in ("open", "closed")
                     and isinstance(r.get("backendNodeId"), int)]
            if not roots:
                return object_id, node
            root_object = await self._resolve_backend(sid, roots[0]["backendNodeId"], context, group)
            inner = await conn.call("Runtime.callFunctionOn", {
                "functionDeclaration": _FN_ROOT_ACTIVE, "objectId": root_object, "returnByValue": False,
                "silent": True}, session_id=sid)
            inner_id = (inner.get("result") or {}).get("objectId")
            if not isinstance(inner_id, str):
                return object_id, node  # el propio anfitrión tiene el foco
            object_id = inner_id
        raise HandsError("verification_failed", "foco demasiado anidado", detail={"reason": "focus_depth"})

    async def _expect_deep_focus(self, resolved: _Resolved) -> None:
        _obj, node = await self._deep_focus(resolved.session_id, resolved.context_id, resolved.group)
        if node is None or node.get("backendNodeId") != resolved.ref.backend_id:
            raise HandsError("verification_failed", "el foco no está en el elemento",
                             detail={"reason": "not_focused"})
        if resolved.ref.frame_id:
            from asuna.hands.cdp.frames import focus_chain
            await focus_chain(self, resolved)

    async def _arm_guard(self, sid: str, object_id: str, *, lock: bool) -> None:
        state = await self._call_fn(sid, object_id, _FN_GUARD_ARM, bool(lock), GUARD_TTL_MS)
        problem = guard_problem(state, lock=lock)
        if problem is not None:
            raise _guard_error(problem, state)

    async def _check_guard(self, sid: str, object_id: str, *, lock: bool) -> None:
        state = await self._call_fn(sid, object_id, _FN_GUARD_CHECK, GUARD_TTL_MS)
        problem = guard_problem(state, lock=lock)
        if problem is not None:
            raise _guard_error(problem, state)

    def _end_guard(self, sid: str, context: int | None, group: str, armed: bool) -> None:
        """Desarma el vigía (si se armó) y libera los objetos, en ese orden, en
        una tarea propia de la conexión: ocurre aunque la acción se cancele y
        sale por el socket antes que la siguiente acción de Shoko."""
        conn = self._conn
        if conn is None or conn.closed:
            return

        async def end() -> None:
            if armed and context is not None:
                with contextlib.suppress(HandsError):
                    await conn.call("Runtime.evaluate", {
                        "expression": _EXPR_GUARD_DISARM, "contextId": context, "returnByValue": True,
                        "silent": True}, session_id=sid, timeout_s=5.0)
            with contextlib.suppress(HandsError):
                await conn.call("Runtime.releaseObjectGroup", {"objectGroup": group},
                                session_id=sid, timeout_s=5.0)

        conn.spawn(end())

    def _spawn_quiet(self, conn: CdpConnection, method: str, params: dict[str, Any], sid: str | None) -> None:
        """Comando de limpieza que no se puede cancelar (tarea de la conexión)."""
        if conn.closed:
            return

        async def run() -> None:
            with contextlib.suppress(HandsError):
                await conn.call(method, params, session_id=sid, timeout_s=5.0)

        conn.spawn(run())

    @staticmethod
    def _node_sensitivity(node: dict[str, Any], label: str = "") -> tuple[str | None, str, str]:
        attrs = _attrs(node)
        tag = str(node.get("nodeName") or "").lower()
        input_type = attrs.get("type", "").strip().lower() if tag == "input" else ""
        if tag == "input" and not input_type:
            input_type = "text"
        if not _is_field(tag, attrs):
            return None, tag, input_type
        label = label or attrs.get("aria-label", "")
        sensitive = classify_sensitive_field(
            tag=tag, input_type=input_type, autocomplete=attrs.get("autocomplete", ""),
            name_attr=attrs.get("name", ""), id_attr=attrs.get("id", ""), label=label)
        return sensitive, tag, input_type

    async def _sensitivity(self, session_id: str, *, backend_id: int | None = None,
                           object_id: str | None = None, label: str = "") -> tuple[str | None, str, str]:
        """(clase sensible | None, tag, type) leídos del DOM real (no del JS de la página).

        Solo un CAMPO (input, textarea, select o contenteditable) puede ser
        sensible: un enlace «¿Olvidaste tu contraseña?» no lo es.
        """
        node = await self._describe(session_id, backend_id=backend_id, object_id=object_id)
        return self._node_sensitivity(node, label)

    # --- observación ------------------------------------------------------------

    async def tabs(self) -> tuple[PageInfo, ...]:
        async with self._reading():
            conn = self._require_conn()
            result = await conn.call("Target.getTargets")
            pages: list[PageInfo] = []
            for info in result.get("targetInfos") or ():
                if not isinstance(info, dict) or info.get("type") != "page":
                    continue
                target_id = info.get("targetId")
                if not isinstance(target_id, str):
                    continue
                nav_id = ""
                session_id = self._pages.get(target_id)
                url = str(info.get("url") or "")
                if session_id is not None:
                    with contextlib.suppress(HandsError):
                        _frame_id, nav_id, url = await self._main_frame(session_id)
                pages.append(PageInfo(tab_id=target_id, url=url, title=str(info.get("title") or ""),
                                      nav_id=nav_id))
            return tuple(pages)

    async def switch_tab(self, tab_id: str) -> PageInfo:
        async with self._op_lock():
            target, _sid = await self._page(tab_id)
            page = await self._page_info(target)
            self._current = target
            self._refs.clear()
            return page

    async def new_tab(self, url: str = "about:blank") -> PageInfo:
        url = validate_navigation_url(url)
        async with self._op_lock():
            conn = self._require_conn()
            result = await conn.call("Target.createTarget", {"url": "about:blank"})
            target = result.get("targetId")
            if not isinstance(target, str):
                raise HandsError("browser_unavailable", detail={"reason": "create_target"})
            self._created_tabs.add(target)
            await self._wait_page_attached(target)
            await self._page(target)
            self._current = target
            self._refs.clear()
            page = await self._page_info(target)
        return await self.navigate(url) if url != "about:blank" else page

    async def close_tab(self, tab_id: str) -> bool:
        async with self._op_lock():
            if tab_id not in self._created_tabs:
                raise HandsError("out_of_scope", "Solo puedo cerrar pestañas creadas por esta tarea.")
            self._tab_session(tab_id)
            result = await self._require_conn().call("Target.closeTarget", {"targetId": tab_id})
            if not result.get("success"):
                raise HandsError("verification_failed", "No se confirmó el cierre de la pestaña.", attempted=True)
            self._created_tabs.discard(tab_id)
            self._pages.pop(tab_id, None)
            self._refs.clear()
            if self._current == tab_id:
                self._current = next(iter(self._pages), None)
            return True

    async def history(self, direction: str) -> PageInfo:
        if direction not in ("back", "forward"):
            raise HandsError("invalid_args")
        async with self._op_lock():
            target, sid = await self._page(None)
            conn = self._require_conn()
            history = await conn.call("Page.getNavigationHistory", session_id=sid)
            entries = history.get("entries", [])
            index = history.get("currentIndex", -1) + (-1 if direction == "back" else 1)
            if not 0 <= index < len(entries):
                raise HandsError("not_found", "No hay otra página en esa dirección.")
            entry = entries[index]
            validate_navigation_url(entry.get("url", ""))
            with conn.stream("Page.lifecycleEvent", session_id=sid) as lifecycle:
                await conn.call("Page.navigateToHistoryEntry", {"entryId": entry["id"]}, session_id=sid)
                # Navigation may be served from bfcache; verify the history entry
                # itself rather than require a load event that might never fire.
                deadline = asyncio.get_running_loop().time() + 15
                while True:
                    fresh = await conn.call("Page.getNavigationHistory", session_id=sid)
                    current = fresh.get("currentIndex", -1)
                    fresh_entries = fresh.get("entries", [])
                    if 0 <= current < len(fresh_entries) and fresh_entries[current].get("id") == entry["id"]:
                        break
                    if asyncio.get_running_loop().time() >= deadline:
                        raise HandsError("verification_failed", "No confirmé el cambio de página.", attempted=True)
                    with contextlib.suppress(HandsError):
                        await lifecycle.next(timeout_s=0.15)
            self._refs.clear()
            return await self._page_info(target)

    async def end_task(self) -> None:
        self._created_tabs.clear()
        self.set_submit_policy(())

    async def navigate(self, url: str, *, tab_id: str | None = None, timeout_s: float = 30.0) -> PageInfo:
        url = validate_navigation_url(url)
        if not (isinstance(timeout_s, (int, float)) and 0 < timeout_s <= 300):
            raise HandsError("invalid_args", "plazo de navegación inválido")
        async with self._op_lock():
            try:
                target_id, session_id = await self._page(tab_id)
                conn = self._require_conn()
            except HandsError as exc:
                raise _not_attempted(exc) from None
            self._current = target_id
            loop = asyncio.get_running_loop()
            deadline = loop.time() + timeout_s
            with conn.stream("Page.lifecycleEvent", session_id=session_id) as lifecycle:
                try:
                    result = await conn.call("Page.navigate", {"url": url}, session_id=session_id,
                                             timeout_s=timeout_s)
                except HandsError as exc:
                    raise _as_attempted(exc) from None
                error_text = result.get("errorText")
                if error_text:
                    net_error = str(error_text) if re.fullmatch(r"net::[A-Z_]{1,64}", str(error_text)) else "other"
                    raise HandsError("io_error", "la navegación falló", attempted=True,
                                     detail={"reason": "navigation_failed", "net_error": net_error})
                loader = result.get("loaderId")
                if isinstance(loader, str):
                    try:
                        await lifecycle.wait(
                            lambda p: p.get("name") == "load" and p.get("loaderId") == loader,
                            timeout_s=max(0.0, deadline - loop.time()))
                    except HandsError as exc:
                        raise _as_attempted(exc) from None
            try:
                return await self._page_info(target_id)
            except HandsError as exc:
                raise _as_attempted(exc) from None

    async def snapshot(self, *, tab_id: str | None = None, max_nodes: int = 250) -> WebSnapshot:
        if not (isinstance(max_nodes, int) and 1 <= max_nodes <= 2000):
            raise HandsError("invalid_args", "max_nodes fuera de rango")
        from asuna.hands.cdp.frames import snapshot
        async with self._reading():
            return await snapshot(self, tab_id, max_nodes)

    def _element_from(self, item: tuple[dict[str, Any], dict[str, Any], dict[str, Any]], epoch: int, n: int,
                      target_id: str, loader: str) -> tuple[WebElement, _Ref]:
        node, described, js = item
        role = _ax_value(node.get("role"))
        name = _ax_value(node.get("name"))
        props = _ax_props(node)
        attrs = _attrs(described)
        tag = str(described.get("nodeName") or "").lower()
        input_type = attrs.get("type", "").strip().lower() if tag == "input" else ""
        if tag == "input" and not input_type:
            input_type = "text"
        sensitive = None
        if _is_field(tag, attrs) or js.get("ce"):
            sensitive = classify_sensitive_field(
                tag=tag, input_type=input_type, autocomplete=attrs.get("autocomplete", ""),
                name_attr=attrs.get("name", ""), id_attr=attrs.get("id", ""), label=name)
        is_password = (tag == "input" and input_type == "password") or sensitive == "password"
        disabled = bool(props.get("disabled")) or bool(js.get("disabled"))
        read_only = bool(js.get("readOnly")) or bool(props.get("readonly"))
        editable = (bool(props.get("editable")) or tag == "textarea"
                    or (tag == "input" and input_type in TEXT_INPUT_TYPES) or bool(js.get("ce")))
        editable = editable and not disabled and not read_only and tag != "select"
        value: str | None = None
        if role in _CHECKABLE_ROLES:
            checked = props.get("checked")
            value = str(checked).lower() if checked is not None else None
        elif sensitive is None and input_type not in _NO_VALUE_INPUT_TYPES and js.get("value") is not None:
            value = str(js.get("value"))[:VALUE_MAX_CHARS]
        rect = None
        raw_rect = js.get("rect")
        if isinstance(raw_rect, list) and len(raw_rect) == 4:
            try:
                left, top, right, bottom = (int(round(float(v))) for v in raw_rect)
                if right > left and bottom > top:
                    rect = Rect(left, top, right, bottom)
            except (TypeError, ValueError):
                rect = None
        href = js.get("href") if isinstance(js.get("href"), str) else None
        ref = f"w{epoch}.{n}"
        element = WebElement(
            ref=ref, role=role, name=name[:NAME_MAX_CHARS], tag=tag, input_type=input_type, value=value,
            href=href, editable=editable, focusable=bool(props.get("focusable")), disabled=disabled,
            is_password=is_password, in_form=bool(js.get("inForm")),
            form_method=str(js.get("formMethod") or ""),
            form_action_origin=normalize_origin(str(js.get("formAction") or "")) or "",
            rect=rect,
        )
        ref_info = _Ref(ref=ref, epoch=epoch, tab_id=target_id, nav_id=loader,
                        backend_id=int(node["backendDOMNodeId"]), role=role, name=name)
        return element, ref_info

    async def read_text(self, *, ref: str | None = None, max_chars: int = 20_000) -> tuple[str, bool]:
        if not (isinstance(max_chars, int) and 1 <= max_chars <= 1_000_000):
            raise HandsError("invalid_args", "max_chars fuera de rango")
        async with self._reading():
            if ref is None:
                _target_id, session_id = await self._page(None)
                frame_id, loader, _url = await self._main_frame(session_id)
                context = await self._world(session_id, frame_id, loader)
                result = await self._eval(session_id, context, _EXPR_PAGE_TEXT % max_chars)
                value = result.get("value") if isinstance(result.get("value"), dict) else {}
                if value.get("pdf") is True:
                    from asuna.hands.cdp.documents import read_locked
                    document = await read_locked(self)
                    text = "PDF (copia actual de la pestaña):\n" + document["text"]
                    if document.get("unreadable_pages"):
                        text += f"\nPáginas sin texto legible: {document['unreadable_pages']}."
                    return text[:max_chars], bool(document.get("truncated")) or len(text) > max_chars
                from asuna.hands.cdp.frames import append_text
                return await append_text(self, session_id, loader,
                                         str(value.get("t") or "")[:max_chars], bool(value.get("more")), max_chars)
            else:
                resolved = await self._revalidate(ref)
                try:
                    sensitive, _tag, _type = await self._sensitivity(
                        resolved.session_id, backend_id=resolved.ref.backend_id, label=resolved.ref.name)
                    if sensitive is not None:
                        raise HandsError("policy_denied", "no se leen campos sensibles",
                                         detail={"reason": sensitive})
                    value = await self._call_fn(resolved.session_id, resolved.object_id, _FN_ELEMENT_TEXT, max_chars)
                finally:
                    self._release(resolved.session_id, resolved.group)
                value = value if isinstance(value, dict) else {}
            return str(value.get("t") or "")[:max_chars], bool(value.get("more"))

    async def read_document(self, *, page: int | None = None) -> dict:
        if page is not None and (type(page) is not int or not 1 <= page <= 1000):
            raise HandsError("invalid_args", "Indica una página válida del PDF.")
        from asuna.hands.cdp.documents import read_locked
        async with self._reading():
            return await read_locked(self, page_number=page)

    async def screenshot(self, *, max_width: int = 1400, tab_id: str | None = None) -> Capture:
        if not (isinstance(max_width, int) and 16 <= max_width <= 10_000):
            raise HandsError("invalid_args", "max_width fuera de rango")
        async with self._reading():
            _target_id, session_id = await self._page(tab_id)
            conn = self._require_conn()
            frame_id, loader, _url = await self._main_frame(session_id)
            metrics = await conn.call("Page.getLayoutMetrics", session_id=session_id)
            viewport = metrics.get("cssVisualViewport") or {}
            width = float(viewport.get("clientWidth") or 0)
            height = float(viewport.get("clientHeight") or 0)
            if width <= 0 or height <= 0:
                raise HandsError("verification_failed", "la página no tiene área visible",
                                 detail={"reason": "viewport"})
            context = await self._world(session_id, frame_id, loader)
            dpr_result = await self._eval(session_id, context, "window.devicePixelRatio")
            dpr = float(dpr_result.get("value") or 1.0)
            if not 0.25 <= dpr <= 8:
                dpr = 1.0
            scale = min(1.0, (max_width - 0.5) / (width * dpr))
            shot = await conn.call("Page.captureScreenshot", {
                "format": "png", "fromSurface": True, "captureBeyondViewport": False,
                "clip": {"x": float(viewport.get("pageX") or 0), "y": float(viewport.get("pageY") or 0),
                         "width": width, "height": height, "scale": scale},
            }, session_id=session_id, timeout_s=20.0)
            try:
                png = base64.b64decode(str(shot.get("data") or ""), validate=True)
            except ValueError:
                raise HandsError("verification_failed", "la captura no se pudo decodificar",
                                 detail={"reason": "png"}) from None
            png_w, png_h = png_dimensions(png)
            if png_w > max_width:
                raise HandsError("verification_failed", "la captura excede el ancho pedido",
                                 detail={"reason": "scale"})
            fresh_frame, fresh_loader, fresh_url = await self._main_frame(session_id)
            if (fresh_frame, fresh_loader, fresh_url) != (frame_id, loader, _url):
                raise HandsError("navigation_changed", "La página cambió mientras se capturaba; descarté la imagen.")
            return Capture(capture_id=uuid.uuid4().hex, hwnd=None,
                           rect=Rect(0, 0, int(round(width * dpr)), int(round(height * dpr))),
                           png=png, width=png_w, height=png_h, taken_monotonic=time.monotonic())

    # --- acciones -----------------------------------------------------------------

    async def click(self, ref: str) -> WebActionResult:
        async with self._op_lock():
            result = await self._click_locked(ref)
            assert result is not None
            return result

    async def _click_locked(self, ref: str, *, observe_navigation: bool = True) -> WebActionResult | None:
        try:
            conn = self._require_conn()
            resolved = await self._revalidate(ref)
        except HandsError as exc:
            raise _not_attempted(exc) from None
        sid = resolved.session_id
        backend_id = resolved.ref.backend_id
        attempted = False
        hit_group_obj: str | None = None
        try:
            try:
                await conn.call("DOM.scrollIntoViewIfNeeded", {"backendNodeId": backend_id}, session_id=sid)
                quads = await conn.call("DOM.getContentQuads", {"backendNodeId": backend_id}, session_id=sid)
            except HandsError as exc:
                if exc.code == "internal" and exc.detail.get("cdp_kind") == "no_layout":
                    raise HandsError("verification_failed", "el elemento no está visible",
                                     detail={"reason": "not_visible"}) from None
                raise
            metrics = await conn.call("Page.getLayoutMetrics", session_id=sid)
            viewport = metrics.get("cssLayoutViewport") or metrics.get("cssVisualViewport") or {}
            point = clickable_point(quads.get("quads") or (), float(viewport.get("clientWidth") or 0),
                                    float(viewport.get("clientHeight") or 0))
            if point is None:
                raise HandsError("verification_failed", "el elemento no está visible",
                                 detail={"reason": "not_visible"})
            x, y = point
            hit = await conn.call("DOM.getNodeForLocation",
                                  {"x": int(x), "y": int(y), "includeUserAgentShadowDOM": False},
                                  session_id=sid)
            hit_backend = hit.get("backendNodeId")
            if hit_backend != backend_id:
                if not isinstance(hit_backend, int):
                    raise HandsError("target_changed", "otro elemento cubre el objetivo",
                                     detail={"reason": "obscured"})
                try:
                    hit_group_obj = await self._resolve_backend(sid, hit_backend, resolved.context_id,
                                                                resolved.group)
                    inside = await self._call_fn(sid, resolved.object_id, _FN_CONTAINS,
                                                 {"objectId": hit_group_obj})
                except HandsError:
                    inside = False
                if inside is not True:
                    raise HandsError("target_changed", "otro elemento cubre el objetivo",
                                     detail={"reason": "obscured"})
            before_loader = await self._check_document(resolved)
            from asuna.hands.cdp.frames import input_point
            input_sid, x, y = await input_point(self, resolved, x, y)
            mark = self._blocked_seq
            with self._nav_stream(sid) as stream:
                await conn.call("Input.dispatchMouseEvent",
                                {"type": "mouseMoved", "x": x, "y": y, "button": "none", "buttons": 0},
                                session_id=input_sid)
                attempted = True
                await self._mouse_click(conn, input_sid, x, y)
                if observe_navigation:
                    await self._observe_navigation(stream, resolved.frame_id)
            if not observe_navigation:
                # Download capture verifies its file, not a page navigation.
                # Querying the renderer here can block on its held response.
                return None
            return await self._finish_element(resolved, before_loader, mark)
        except HandsError as exc:
            raise (_as_attempted(exc) if attempted else _not_attempted(exc)) from None
        finally:
            self._release(sid, resolved.group)

    async def _mouse_click(self, conn: CdpConnection, sid: str, x: float, y: float) -> None:
        """mousePressed + mouseReleased. Si algo corta a medias (error o
        cancelación), el botón se suelta igual con una tarea propia de la
        conexión: el renderizador nunca se queda con el botón apretado."""
        released = False
        try:
            await conn.call("Input.dispatchMouseEvent",
                            {"type": "mousePressed", "x": x, "y": y, "button": "left", "buttons": 1,
                             "clickCount": 1}, session_id=sid)
            await conn.call("Input.dispatchMouseEvent",
                            {"type": "mouseReleased", "x": x, "y": y, "button": "left", "buttons": 0,
                             "clickCount": 1}, session_id=sid)
            released = True
        finally:
            if not released:
                self._spawn_quiet(conn, "Input.dispatchMouseEvent",
                                  {"type": "mouseReleased", "x": x, "y": y, "button": "left", "buttons": 0,
                                   "clickCount": 1}, sid)

    async def fill(self, ref: str, text: str, *, clear: bool = True) -> WebActionResult:
        if not isinstance(text, str) or len(text) > FILL_MAX_CHARS:
            raise HandsError("invalid_args", "texto inválido o demasiado largo")
        if not text_is_encodable(text):
            raise HandsError("invalid_args", "el texto tiene caracteres no representables",
                             detail={"reason": "encoding"})
        async with self._op_lock():
            attempted = False
            armed = False
            resolved: _Resolved | None = None
            try:
                conn = self._require_conn()
                resolved = await self._revalidate(ref)
                sid, obj = resolved.session_id, resolved.object_id
                sensitive, tag, input_type = await self._sensitivity(
                    sid, backend_id=resolved.ref.backend_id, label=resolved.ref.name)
                if sensitive is not None:
                    raise HandsError("policy_denied", "Shoko no escribe en campos sensibles",
                                     detail={"reason": sensitive})
                state = await self._call_fn(sid, obj, _FN_FIELD_STATE, FIELD_READ_MAX_CHARS)
                state = state if isinstance(state, dict) else {}
                if state.get("ce"):
                    # contenteditable heredado: el nombre accesible también decide.
                    inherited = classify_sensitive_field(tag=tag, label=resolved.ref.name)
                    if inherited is not None:
                        raise HandsError("policy_denied", "Shoko no escribe en campos sensibles",
                                         detail={"reason": inherited})
                is_text = tag == "textarea" or (tag == "input" and input_type in TEXT_INPUT_TYPES)
                if not is_text and not state.get("ce"):
                    raise HandsError("pattern_unsupported", "el elemento no admite texto",
                                     detail={"reason": "not_editable"})
                if state.get("disabled") or state.get("readOnly"):
                    raise HandsError("read_only", "el campo no se puede editar")
                if state.get("value") is None and not clear:
                    raise HandsError("pattern_unsupported", "el campo ya tiene demasiado texto",
                                     detail={"reason": "value_too_long"})
                before = str(state.get("value") or "")
                before_loader = await self._check_document(resolved)
                mark = self._blocked_seq
                await conn.call("DOM.focus", {"backendNodeId": resolved.ref.backend_id}, session_id=sid)
                prepared = await self._call_fn(sid, obj, _FN_PREPARE, bool(clear))
                # Foco PROFUNDO por CDP (atraviesa shadow roots cerradas) justo
                # antes de teclear; luego el vigía cuida cada trozo.
                await self._expect_deep_focus(resolved)
                armed = True
                await self._arm_guard(sid, obj, lock=True)
                attempted = True
                if prepared == "no_caret":
                    await self._key(sid, "End")
                    await self._check_guard(sid, obj, lock=True)
                if text:
                    for chunk in split_text_chunks(text):
                        if resolved.ref.frame_id:
                            await self._expect_deep_focus(resolved)
                        await conn.call("Input.insertText", {"text": chunk}, session_id=sid)
                        await self._check_guard(sid, obj, lock=True)
                elif clear:
                    await self._key(sid, "Backspace")
                    await self._check_guard(sid, obj, lock=True)
                expected = text if clear else before + text
                read = await self._call_fn(sid, obj, _FN_READ_VALUE, len(expected) + 1024)
                read = read if isinstance(read, dict) else {}
                after = read.get("v")
                if not isinstance(after, str) or not _same_text(
                        after, expected, rich=bool(state.get("ce")) and not is_text):
                    raise HandsError("verification_failed", "el valor escrito no coincide",
                                     detail={"reason": "value_mismatch"})
                await self._expect_deep_focus(resolved)  # post-condición, también por CDP
                return await self._finish_element(resolved, before_loader, mark, value=after)
            except HandsError as exc:
                raise (_as_attempted(exc) if attempted else _not_attempted(exc)) from None
            finally:
                if resolved is not None:
                    self._end_guard(resolved.session_id, resolved.context_id, resolved.group, armed)

    async def upload(self, ref: str, path: str, *, expected_sha256: str) -> WebActionResult:
        if not os.path.isabs(path) or not re.fullmatch(r"[a-f0-9]{64}", expected_sha256):
            raise HandsError("invalid_args")
        async with self._op_lock():
            resolved = await self._revalidate(ref)
            sid, obj = resolved.session_id, resolved.object_id
            conn = self._require_conn()
            attempted = False
            try:
                node = await self._describe(sid, backend_id=resolved.ref.backend_id)
                attrs = _attrs(node)
                if str(node.get("nodeName", "")).lower() != "input" or attrs.get("type", "").lower() != "file" or "disabled" in attrs:
                    raise HandsError("target_changed", "Ese elemento no admite adjuntos.")
                def read_upload():
                    with open(path, "rb") as source:
                        return source.read(16 * 1024 * 1024 + 1)
                data = await asyncio.to_thread(read_upload)
                size, digest = len(data), hashlib.sha256(data).hexdigest()
                if digest != expected_sha256 or size > 16 * 1024 * 1024:
                    raise HandsError("target_changed", "El archivo cambió o excede el límite de adjuntos.")
                # File(path) conserva dependencia del disco: al borrar el staging,
                # un envío posterior falla con NotFoundError. Construir un File
                # de bytes en memoria antes de notificar a la página; también sus
                # listeners de change reciben esa copia duradera e inmutable.
                chunks = await conn.call("Runtime.callFunctionOn", {
                    "objectId": obj, "functionDeclaration": "function(){return [];}",
                    "returnByValue": False, "objectGroup": resolved.group, "silent": True
                }, session_id=sid)
                chunks_id = (chunks.get("result") or {}).get("objectId")
                if not chunks_id or chunks.get("exceptionDetails"):
                    raise HandsError("verification_failed", "No pude preparar los bytes del adjunto.")
                for offset in range(0, size, 196608):
                    await self._call_fn(sid, chunks_id, """function(chunk){
                        const raw=atob(chunk), bytes=new Uint8Array(raw.length);
                        for(let i=0;i<raw.length;i++)bytes[i]=raw.charCodeAt(i);
                        this.push(bytes);return this.length;
                    }""", base64.b64encode(data[offset:offset + 196608]).decode("ascii"))
                loader = await self._check_document(resolved)
                mark = self._blocked_seq
                attempted = True
                applied = await self._call_fn(sid, obj, """function(chunks,name,type){
                    if(!this.isConnected || this.localName!=='input' || this.type!=='file' || this.disabled)return false;
                    const transfer=new DataTransfer();
                    transfer.items.add(new File(chunks,name,{type}));
                    this.files=transfer.files;
                    this.dispatchEvent(new Event('input',{bubbles:true,composed:true}));
                    this.dispatchEvent(new Event('change',{bubbles:true}));
                    return true;
                }""", {"objectId": chunks_id}, os.path.basename(path), mimetypes.guess_type(path)[0] or "application/octet-stream")
                if applied is not True:
                    raise HandsError("target_changed", "El campo de adjuntos cambió.")
                # Read the actual File held by the input, in an isolated world.
                # Chunking works on HTTP too, without requiring crypto.subtle.
                result = await conn.call("Runtime.callFunctionOn", {
                    "objectId": obj, "functionDeclaration": "function(){return this.files.length===1 ? this.files[0] : null;}",
                    "returnByValue": False, "objectGroup": resolved.group, "silent": True
                }, session_id=sid)
                file_obj = (result.get("result") or {}).get("objectId")
                if not file_obj:
                    raise HandsError("verification_failed", "El campo no conservó el adjunto.")
                meta = await self._call_fn(sid, file_obj, "function(){return {name:this.name,size:this.size};}")
                if meta != {"name": os.path.basename(path), "size": size}:
                    raise HandsError("verification_failed", "El archivo adjuntado no coincide.")
                actual = hashlib.sha256()
                for offset in range(0, size, 196608):
                    chunk = await conn.call("Runtime.callFunctionOn", {
                        "objectId": file_obj, "functionDeclaration": """async function(offset) {
                          const bytes = new Uint8Array(await this.slice(offset,offset+196608).arrayBuffer());
                          let text=''; for(let i=0;i<bytes.length;i+=8192) text+=String.fromCharCode(...bytes.subarray(i,i+8192));
                          return btoa(text);
                        }""", "arguments": [{"value": offset}], "awaitPromise": True,
                        "returnByValue": True, "silent": True
                    }, session_id=sid)
                    if chunk.get("exceptionDetails"):
                        raise HandsError("verification_failed", "No pude leer los bytes del adjunto en la página.")
                    actual.update(base64.b64decode((chunk.get("result") or {}).get("value", ""), validate=True))
                same = await self._call_fn(sid, obj, "function(file){return this.isConnected && this.files.length===1 && this.files[0]===file;}", {"objectId": file_obj})
                if actual.hexdigest() != digest or same is not True:
                    raise HandsError("verification_failed", "La página cambió el adjunto.")
                return await self._finish_element(resolved, loader, mark, value=os.path.basename(path))
            except HandsError as exc:
                raise (_as_attempted(exc) if attempted else _not_attempted(exc)) from None
            finally:
                self._release(sid, resolved.group)

    async def select_option(self, ref: str, option: str) -> WebActionResult:
        if not isinstance(option, str) or not option or len(option) > 1000:
            raise HandsError("invalid_args", "opción inválida")
        async with self._op_lock():
            try:
                resolved = await self._revalidate(ref)
            except HandsError as exc:
                raise _not_attempted(exc) from None
            sid = resolved.session_id
            attempted = False
            try:
                sensitive, tag, _type = await self._sensitivity(
                    sid, backend_id=resolved.ref.backend_id, label=resolved.ref.name)
                if tag != "select":
                    raise HandsError("pattern_unsupported", "el elemento no es una lista <select>",
                                     detail={"reason": "not_select"})
                if sensitive is not None:
                    raise HandsError("policy_denied", "Shoko no llena campos sensibles",
                                     detail={"reason": sensitive})
                state = await self._call_fn(sid, resolved.object_id, _FN_FIELD_STATE, VALUE_MAX_CHARS)
                if isinstance(state, dict) and state.get("disabled"):
                    raise HandsError("read_only", "la lista está deshabilitada")
                found = await self._call_fn(sid, resolved.object_id, _FN_FIND_OPTION, option)
                found = found if isinstance(found, dict) else {"error": "not_found"}
                error = found.get("error")
                if error == "not_found":
                    raise HandsError("not_found", "no existe esa opción", detail={"reason": "option"})
                if error in ("ambiguous", "option_disabled"):
                    raise HandsError("invalid_args", "opción ambigua o deshabilitada", detail={"reason": error})
                if error is not None or not isinstance(found.get("index"), int):
                    raise HandsError("pattern_unsupported", detail={"reason": "not_select"})
                index = found["index"]
                before_loader = await self._check_document(resolved)
                mark = self._blocked_seq
                with self._nav_stream(sid) as stream:
                    attempted = True
                    await self._call_fn(sid, resolved.object_id, _FN_APPLY_OPTION, index)
                    check = await self._call_fn(sid, resolved.object_id, _FN_READ_SELECT, index)
                    check = check if isinstance(check, dict) else {}
                    if not check.get("selected") or check.get("value") != found.get("value"):
                        # El `change` de la página pudo navegar o revertirla.
                        await self._observe_navigation(stream, resolved.frame_id)
                        raise HandsError("verification_failed", "la opción no quedó elegida",
                                         detail={"reason": "value_mismatch"})
                    await self._observe_navigation(stream, resolved.frame_id)
                return await self._finish_element(resolved, before_loader, mark,
                                          value=str(found.get("value")))
            except HandsError as exc:
                raise (_as_attempted(exc) if attempted else _not_attempted(exc)) from None
            finally:
                self._release(sid, resolved.group)

    async def press(self, key: str, *, ref: str | None = None) -> WebActionResult:
        name = normalize_key(key)
        # Solo Tab y Escape se permiten sobre un campo sensible (no editan).
        deny_sensitive = name not in _KEYS_SAFE_ON_SENSITIVE
        # Backspace/Delete editan: foco bloqueado. Enter y las de navegación
        # mueven el foco a propósito (menús, radios, listas): se vigilan.
        lock = name in _KEYS_STRICT
        async with self._op_lock():
            attempted = False
            armed = False
            sid: str | None = None
            context: int | None = None
            group: str | None = None
            try:
                conn = self._require_conn()
                if ref is not None:
                    resolved = await self._revalidate(ref)
                    target_id, sid = resolved.ref.tab_id, resolved.session_id
                    frame_id, context, group = resolved.frame_id, resolved.context_id, resolved.group
                    sensitive, _tag, _type = await self._sensitivity(
                        sid, backend_id=resolved.ref.backend_id, label=resolved.ref.name)
                    if sensitive is not None and deny_sensitive:
                        raise HandsError("policy_denied", "Shoko no teclea en campos sensibles",
                                         detail={"reason": sensitive})
                    before_loader = await self._check_document(resolved)
                    await conn.call("DOM.focus", {"backendNodeId": resolved.ref.backend_id}, session_id=sid)
                    await self._expect_deep_focus(resolved)
                    target_obj, node = await self._deep_focus(sid, context, group)
                    if node is None or node.get("backendNodeId") != resolved.ref.backend_id:
                        raise HandsError("verification_failed", "el elemento no tomó el foco",
                                         detail={"reason": "not_focused"})
                else:
                    target_id, sid = await self._page(None)
                    frame_id, before_loader, _u = await self._main_frame(sid)
                    context = await self._world(sid, frame_id, before_loader)
                    group = f"shoko-{uuid.uuid4().hex[:12]}"
                    # Sin ref, la tecla va al foco PROFUNDO, resuelto por CDP
                    # (una contraseña en una shadow root cerrada también cuenta).
                    target_obj, node = await self._deep_focus(sid, context, group)
                    if node is not None and deny_sensitive:
                        if str(node.get("nodeName") or "").lower() in ("iframe", "frame"):
                            raise HandsError("policy_denied", "el foco está dentro de un marco que Shoko no observa",
                                             detail={"reason": "focus_in_frame"})
                        sensitive, _tag, _type = self._node_sensitivity(node)
                        if sensitive is not None:
                            raise HandsError("policy_denied", "Shoko no teclea en campos sensibles",
                                             detail={"reason": sensitive})
                if target_obj is not None and node is not None and node.get("nodeType") == 1 \
                        and str(node.get("nodeName") or "").lower() not in ("iframe", "frame"):
                    armed = True
                    await self._arm_guard(sid, target_obj, lock=lock)
                mark = self._blocked_seq
                with self._nav_stream(sid) as stream:
                    attempted = True
                    await self._key(sid, name)
                    if armed and target_obj is not None:
                        await self._after_key(sid, target_obj, lock=lock)
                    await self._observe_navigation(stream, frame_id)
                if ref is not None:
                    return await self._finish_element(resolved, before_loader, mark)
                return await self._finish(target_id, before_loader, mark)
            except HandsError as exc:
                raise (_as_attempted(exc) if attempted else _not_attempted(exc)) from None
            finally:
                if sid is not None and group is not None:
                    self._end_guard(sid, context, group, armed)

    async def _after_key(self, sid: str, target_obj: str, *, lock: bool) -> None:
        """Post-condición de `press()`: el vigía no vio desvíos. Si la tecla
        hizo navegar, el documento (y su vigía) ya no existe: no hay qué mirar."""
        try:
            await self._check_guard(sid, target_obj, lock=lock)
        except HandsError as exc:
            if exc.code != "target_gone":
                raise

    async def _key(self, sid: str, name: str) -> None:
        """keyDown + keyUp. Si algo corta a medias, la tecla se suelta igual
        (tarea propia de la conexión, no cancelable)."""
        key, code, vk, text = _KEYS[name]
        conn = self._require_conn()
        down: dict[str, Any] = {"type": "keyDown" if text else "rawKeyDown", "key": key, "code": code,
                                "windowsVirtualKeyCode": vk, "nativeVirtualKeyCode": vk}
        if text:
            down["text"] = text
            down["unmodifiedText"] = text
        up = {"type": "keyUp", "key": key, "code": code, "windowsVirtualKeyCode": vk, "nativeVirtualKeyCode": vk}
        released = False
        try:
            await conn.call("Input.dispatchKeyEvent", down, session_id=sid)
            await conn.call("Input.dispatchKeyEvent", up, session_id=sid)
            released = True
        finally:
            if not released:
                self._spawn_quiet(conn, "Input.dispatchKeyEvent", up, sid)

    # --- descargas ------------------------------------------------------------------

    async def download(self, *, dest_dir: str, ref: str | None = None, url: str | None = None,
                       timeout_s: float = 120.0) -> DownloadResult:
        if (ref is None) == (url is None):
            raise HandsError("invalid_args", "download necesita ref o url (solo uno)")
        if not isinstance(dest_dir, str) or not dest_dir or not os.path.isabs(dest_dir):
            raise HandsError("invalid_args", "el destino debe ser una ruta absoluta")
        if not (isinstance(timeout_s, (int, float)) and 1 <= timeout_s <= 3600):
            raise HandsError("invalid_args", "plazo de descarga inválido")
        if url is not None:
            url = validate_navigation_url(url)
            if url == "about:blank":
                raise HandsError("invalid_args", "about:blank no es descargable")
        dest = os.path.abspath(dest_dir)
        await asyncio.to_thread(prepare_download_directory, dest)
        async with self._op_lock():
            try:
                conn = self._require_conn()
                _target_id, sid = await self._page(None)
                await self._main_frame(sid)
                # Lo pedido: la `url` o el `href` del enlace (None si no es un enlace).
                expected = url if ref is None else await self._link_href(ref)
            except HandsError as exc:
                raise _not_attempted(exc) from None
            # Pestaña donde ocurre la navegación que se convierte en descarga.
            ref_info = self._refs.get(ref) if ref is not None else None
            stage_sid = self._pages.get(ref_info.tab_id, sid) if ref_info is not None else sid
            staged = False
            try:
                temp_dir = await asyncio.to_thread(tempfile.mkdtemp, prefix=".shoko-descarga-", dir=dest)
            except OSError:
                raise HandsError("io_error", "no se pudo preparar la descarga",
                                 detail={"reason": "temp_dir"}) from None
            loop = asyncio.get_running_loop()
            deadline = loop.time() + timeout_s
            downloads: dict[str, dict[str, str]] = {}  # guid → {url, name, state}
            chosen: str | None = None
            mismatch_at: float | None = None
            attempted = False
            events = conn.stream(("Browser.downloadWillBegin", "Browser.downloadProgress"))
            self._redirects = {}
            try:
                await conn.call("Browser.setDownloadBehavior", {
                    "behavior": "allowAndName", "downloadPath": temp_dir, "eventsEnabled": True})
                if expected is not None:
                    # Lo que el navegador mostraría (PDF, imagen, texto, JSON) se
                    # descarga igual: solo la respuesta pedida, solo mientras dura esto.
                    self._force_attachment = expected
                    staged = await self._set_response_stage(conn, stage_sid, True)
                if ref is not None:
                    try:
                        await self._click_locked(ref)
                    except HandsError as exc:
                        attempted = exc.attempted
                        raise
                    attempted = True
                else:
                    attempted = True
                    result = await conn.call("Page.navigate", {"url": url}, session_id=sid,
                                             timeout_s=max(1.0, min(60.0, deadline - loop.time())))
                    error_text = str(result.get("errorText") or "")
                    if error_text and error_text != "net::ERR_ABORTED":
                        raise HandsError("io_error", "la descarga falló", attempted=True,
                                         detail={"reason": "navigation_failed"})
                while True:
                    # Tras ver una descarga que no es la pedida, se espera un rato
                    # corto a la pedida; si no llega, se falla (no se acepta otra).
                    limit = deadline if chosen is not None or mismatch_at is None \
                        else min(deadline, mismatch_at + DOWNLOAD_MISMATCH_GRACE_S)
                    try:
                        event = await events.next(timeout_s=max(0.0, limit - loop.time()))
                    except HandsError as exc:
                        if exc.code == "timeout" and chosen is None and mismatch_at is not None:
                            raise HandsError("verification_failed", "la página inició otra descarga, no la pedida",
                                             attempted=True, detail={"reason": "download_mismatch"}) from None
                        raise
                    guid = event.params.get("guid")
                    if not isinstance(guid, str):
                        continue
                    is_new = event.name == "Browser.downloadWillBegin" and guid not in downloads
                    _apply_download_event(downloads, event)
                    if is_new:
                        begun = downloads[guid]["url"]
                        if chosen is None and (expected is None
                                               or download_url_matches(expected, begun, self._redirects)):
                            chosen = guid
                        elif chosen is not None and expected is None:
                            raise HandsError("verification_failed", "la página inició varias descargas",
                                             attempted=True, detail={"reason": "multiple_downloads"})
                        else:
                            # No es la pedida: se cancela en cuanto aparece.
                            self._spawn_quiet(conn, "Browser.cancelDownload", {"guid": guid}, None)
                            if chosen is None and mismatch_at is None:
                                mismatch_at = loop.time()
                    elif guid == chosen and downloads[guid]["state"] in _DOWNLOAD_FINAL:
                        break
                entry = downloads[str(chosen)]
                if entry["state"] == "canceled":
                    raise HandsError("io_error", "la descarga se canceló", attempted=True,
                                     detail={"reason": "download_canceled"})
                final, renamed = await asyncio.to_thread(
                    _move_download, os.path.join(temp_dir, str(chosen)), temp_dir, dest, entry["name"])
                size, digest = await asyncio.to_thread(_hash_file, final)
                return DownloadResult(path=final, size=size, sha256=digest, suggested_name=entry["name"],
                                      final_name=os.path.basename(final), renamed_for_collision=renamed,
                                      source_url=entry["url"])
            except HandsError as exc:
                raise (_as_attempted(exc) if attempted else _not_attempted(exc)) from None
            finally:
                self._force_attachment = None
                self._redirects = None
                try:
                    if staged and not conn.closed:
                        await self._set_response_stage(conn, stage_sid, False)
                    await self._settle_downloads(conn, events, downloads)
                finally:
                    events.close()
                    # Solo la carpeta temporal PROPIA (dentro del destino): se va
                    # con cualquier parcial de una descarga cancelada o ajena.
                    await _remove_tree_bounded(temp_dir)

    async def _link_href(self, ref: str) -> str | None:
        """`href` absoluto del enlace revalidado, leído en el mundo aislado.

        None si no es un enlace con destino real (un botón o `javascript:` no
        dicen qué se descargará: ahí se acepta una sola descarga)."""
        resolved = await self._revalidate(ref)
        try:
            found = await self._call_fn(resolved.session_id, resolved.object_id, _FN_LINK_HREF,
                                        LINK_HREF_MAX_CHARS)
        finally:
            self._release(resolved.session_id, resolved.group)
        found = found if isinstance(found, dict) else {}
        if found.get("long"):
            raise HandsError("pattern_unsupported", "el enlace es demasiado largo", detail={"reason": "href_too_long"})
        href = found.get("href")
        if not isinstance(href, str) or not href or href.split(":", 1)[0].strip().lower() == "javascript":
            return None
        return href

    @staticmethod
    async def _settle_downloads(conn: CdpConnection, events: EventStream,
                                downloads: dict[str, dict[str, str]]) -> None:
        """Deja el navegador sin descargas propias a medias: deniega nuevas,
        cancela las que sigan en curso (la pedida si falló y cualquier otra que
        la página iniciara) y espera, acotado, a que Chrome suelte sus archivos
        parciales para poder borrar la carpeta temporal."""
        if conn.closed:
            return
        with contextlib.suppress(HandsError):
            await conn.call("Browser.setDownloadBehavior", {"behavior": "deny"}, timeout_s=5.0)
        while True:  # lo que ya llegó (p. ej. una descarga que empezó tarde), sin esperar
            try:
                _apply_download_event(downloads, await events.next(timeout_s=0))
            except HandsError:
                break
        pending = [guid for guid, entry in downloads.items() if entry.get("state") not in _DOWNLOAD_FINAL]
        if not pending:
            return
        for guid in pending:
            with contextlib.suppress(HandsError):
                await conn.call("Browser.cancelDownload", {"guid": guid}, timeout_s=2.0)
        try:
            async with asyncio.timeout(3.0):
                while any(downloads[guid].get("state") not in _DOWNLOAD_FINAL for guid in pending):
                    _apply_download_event(downloads, await events.next(timeout_s=3.0))
        except (TimeoutError, HandsError):
            logger.debug("manos-cdp: una descarga cancelada no confirmó a tiempo")


_DOWNLOAD_FINAL: Final = frozenset({"completed", "canceled"})


def _apply_download_event(downloads: dict[str, dict[str, str]], event: Any) -> None:
    """Anota un `Browser.downloadWillBegin`/`downloadProgress` en `downloads`."""
    params = getattr(event, "params", None)
    if not isinstance(params, dict) or not isinstance(params.get("guid"), str):
        return
    guid = params["guid"]
    if getattr(event, "name", "") == "Browser.downloadWillBegin":
        downloads.setdefault(guid, {"url": str(params.get("url") or ""),
                                    "name": str(params.get("suggestedFilename") or ""), "state": "inProgress"})
    elif guid in downloads:
        state = str(params.get("state") or "")
        if state:
            downloads[guid]["state"] = state


async def _remove_tree_bounded(path: str, *, attempts: int = 10, pause_s: float = 0.2) -> bool:
    """Borra la carpeta temporal propia; reintenta un rato si Windows aún la
    tiene abierta. Devuelve si quedó borrada."""
    try:
        for _attempt in range(attempts):
            await asyncio.to_thread(shutil.rmtree, path, True)
            if not await asyncio.to_thread(os.path.exists, path):
                return True
            await asyncio.sleep(pause_s)
    except asyncio.CancelledError:
        shutil.rmtree(path, ignore_errors=True)
        raise
    logger.debug("manos-cdp: carpeta temporal de descarga sin borrar")
    return False


def _same_text(actual: str, expected: str, *, rich: bool) -> bool:
    def norm(value: str) -> str:
        value = value.replace("\r\n", "\n").replace("\r", "\n")
        if rich:
            value = value.replace("\u00a0", " ").rstrip("\n")
        return value

    return norm(actual) == norm(expected)
