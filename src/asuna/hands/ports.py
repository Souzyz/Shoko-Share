"""Puertos de Manos: la lógica general habla con estas interfaces y nunca con
Win32, UI Automation, CDP ni procesos directamente.

Cada adaptador de plataforma (hoy solo Windows) implementa un puerto y falla
cerrado donde no está probado. Las pruebas del núcleo usan dobles de estos
mismos puertos; las verificaciones reales usan los adaptadores.

Reglas comunes a todos los puertos:
- Errores como `HandsError(code)` con códigos de `models.ERROR_CODES`.
  `attempted=True` significa que el efecto pudo haber ocurrido.
- Ningún método bloquea el hilo de Qt: todo es `async` y el trabajo bloqueante
  vive en otro proceso o en hilos propios.
- Los resultados distinguen lo intentado de lo comprobado.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Literal, Protocol, runtime_checkable

from asuna.hands.models import Capture, MonitorInfo, Rect, UiElement, UiSnapshot, WindowInfo

# --- Escritorio (anfitrión Windows con UI Automation) ---------------------

HostEvent = Literal["user_input", "hotkey", "display_changed", "guard_error", "host_exit"]
EventCallback = Callable[[str, dict[str, Any]], None]


@dataclass(frozen=True)
class WindowMatch:
    """Criterios para encontrar la ventana de una aplicación recién abierta."""

    pids: tuple[int, ...] = ()
    process_names: tuple[str, ...] = ()  # minúsculas, con .exe
    class_names: tuple[str, ...] = ()
    title_contains: str | None = None
    exclude_hwnds: tuple[int, ...] = ()


@runtime_checkable
class DesktopPort(Protocol):
    async def start(self) -> None: ...
    def on_event(self, callback: EventCallback | None) -> None: ...
    async def protect(self, pids: tuple[int, ...]) -> None: ...
    async def monitors(self) -> tuple[MonitorInfo, ...]: ...
    async def windows(self, *, include_minimized: bool = True) -> tuple[WindowInfo, ...]: ...
    async def window_info(self, hwnd: int) -> WindowInfo: ...
    async def folder_path(self, hwnd: int, expect_pid: int) -> str | None: ...
    async def launch(self, path: str, args: tuple[str, ...] = (), cwd: str | None = None) -> int: ...
    async def wait_window(self, match: WindowMatch, timeout_s: float) -> WindowInfo | None: ...
    async def focus(self, hwnd: int, expect_pid: int) -> WindowInfo: ...
    async def place(self, hwnd: int, expect_pid: int, *, rect: Rect | None = None,
                    state: Literal["normal", "maximized", "minimized"] | None = None,
                    monitor: int | None = None) -> WindowInfo: ...
    async def close_window(self, hwnd: int, expect_pid: int) -> bool: ...
    async def snapshot(self, hwnd: int, expect_pid: int, *, max_nodes: int = 400,
                       max_depth: int = 14) -> UiSnapshot: ...
    # Operaciones por elemento: con `hwnd`/`expect_pid`, el anfitrión exige que
    # `ref` salga de una instantánea de ESA ventana y que la ventana siga siendo
    # del mismo proceso; si no, `target_changed` sin intentar nada. Así un
    # elemento observado en otra ventana no hereda la aprobación de esta.
    async def element(self, ref: str, *, hwnd: int | None = None,
                      expect_pid: int | None = None) -> UiElement: ...
    async def set_value(self, ref: str, text: str, *, hwnd: int | None = None,
                        expect_pid: int | None = None) -> str: ...
    async def invoke(self, ref: str, *, hwnd: int | None = None, expect_pid: int | None = None) -> None: ...
    async def toggle(self, ref: str, *, hwnd: int | None = None, expect_pid: int | None = None) -> str: ...
    async def select(self, ref: str, *, hwnd: int | None = None, expect_pid: int | None = None) -> None: ...
    async def expand(self, ref: str, expand: bool = True, *, hwnd: int | None = None,
                     expect_pid: int | None = None) -> None: ...
    async def read_text(self, ref: str, max_chars: int = 20_000, *, hwnd: int | None = None,
                        expect_pid: int | None = None) -> tuple[str, bool]: ...
    async def type_text(self, hwnd: int, expect_pid: int, text: str, *, ref: str | None = None,
                        caret: Literal["end", "keep"] = "end", per_char_delay_ms: int = 8) -> int: ...
    async def keys(self, hwnd: int, expect_pid: int, keys: tuple[str, ...]) -> None: ...
    async def click(self, hwnd: int, expect_pid: int, *, ref: str | None = None,
                    point: tuple[int, int] | None = None, capture_id: str | None = None,
                    button: Literal["left", "right"] = "left", double: bool = False) -> None: ...
    async def capture(self, *, hwnd: int | None = None, monitor: int | None = None,
                      max_width: int = 1600) -> Capture: ...
    async def guard_start(self, *, watch_input: bool, hotkey: str | None) -> bool: ...
    async def guard_arm(self) -> None: ...
    async def guard_stop(self) -> None: ...
    async def stop(self) -> None: ...
    async def reset_stop(self) -> None: ...
    async def close(self) -> None: ...


# --- Navegador (CDP sobre un perfil dedicado de Shoko) --------------------


@dataclass(frozen=True, repr=False)
class PageInfo:
    tab_id: str
    url: str
    title: str
    nav_id: str  # identidad de la navegación: cambia al navegar

    def __repr__(self) -> str:
        return f"PageInfo(tab={self.tab_id!r})"


@dataclass(frozen=True, repr=False)
class WebDialog:
    dialog_id: str
    tab_id: str
    url: str
    kind: Literal["alert", "confirm", "prompt", "beforeunload"]
    message: str
    manual_only: bool = False


@dataclass(frozen=True, repr=False)
class WebElement:
    ref: str
    role: str
    name: str
    tag: str = ""
    input_type: str = ""
    value: str | None = None  # nunca en campos de contraseña
    href: str | None = None
    editable: bool = False
    focusable: bool = False
    disabled: bool = False
    is_password: bool = False
    in_form: bool = False
    form_method: str = ""
    form_action_origin: str = ""
    rect: Rect | None = None

    # Empty for the main document; child origins come from CDP's frame tree.
    frame_origin: str = ""
    frame_id: str = ""

    def __repr__(self) -> str:
        return f"WebElement(ref={self.ref!r}, role={self.role!r})"


@dataclass(frozen=True, repr=False)
class WebSnapshot:
    page: PageInfo
    elements: tuple[WebElement, ...]
    text_excerpt: str = ""  # texto visible acotado (dato NO confiable)
    truncated: bool = False

    def __repr__(self) -> str:
        return f"WebSnapshot(n={len(self.elements)})"


@dataclass(frozen=True, repr=False)
class WebActionResult:
    page: PageInfo
    navigated: bool = False
    value: str | None = None
    blocked_submissions: tuple[dict[str, str], ...] = ()
    # La acción provocó un envío que el guardián bloqueó: la página de error a
    # la que se «navegó» no es un resultado del sitio.
    submission_blocked: bool = False

    def __repr__(self) -> str:
        return f"WebActionResult(navigated={self.navigated})"


@dataclass(frozen=True, repr=False)
class DownloadResult:
    path: str
    size: int
    sha256: str
    suggested_name: str
    final_name: str
    renamed_for_collision: bool = False
    # URL de la que vino el archivo (la de la descarga real, no la que se pidió):
    # el núcleo la compara con el enlace o la URL solicitada.
    source_url: str = ""

    def __repr__(self) -> str:
        return f"DownloadResult(size={self.size})"


@runtime_checkable
class BrowserPort(Protocol):
    def set_dialog_handler(self, handler: Callable[[WebDialog], Awaitable[None]] | None) -> None: ...
    async def wait_dialogs(self) -> None: ...
    def dialog_is_open(self, dialog_id: str) -> bool: ...
    async def wait_dialog_closed(self, dialog_id: str) -> None: ...
    async def respond_dialog(self, dialog_id: str, *, accept: bool, text: str = "") -> bool: ...
    async def ensure(self, *, visible: bool = True) -> PageInfo: ...
    async def tabs(self) -> tuple[PageInfo, ...]: ...
    async def new_tab(self, url: str = "about:blank") -> PageInfo: ...
    async def switch_tab(self, tab_id: str) -> PageInfo: ...
    async def close_tab(self, tab_id: str) -> bool: ...
    async def history(self, direction: Literal["back", "forward"]) -> PageInfo: ...
    async def navigate(self, url: str, *, tab_id: str | None = None,
                       timeout_s: float = 30.0) -> PageInfo: ...
    async def snapshot(self, *, tab_id: str | None = None, max_nodes: int = 250) -> WebSnapshot: ...
    async def click(self, ref: str) -> WebActionResult: ...
    async def fill(self, ref: str, text: str, *, clear: bool = True) -> WebActionResult: ...
    async def upload(self, ref: str, path: str, *, expected_sha256: str) -> WebActionResult: ...
    async def select_option(self, ref: str, option: str) -> WebActionResult: ...
    async def press(self, key: str, *, ref: str | None = None) -> WebActionResult: ...
    async def read_text(self, *, ref: str | None = None, max_chars: int = 20_000) -> tuple[str, bool]: ...
    async def read_document(self, *, page: int | None = None) -> dict: ...
    async def download(self, *, dest_dir: str, ref: str | None = None, url: str | None = None,
                       timeout_s: float = 120.0) -> DownloadResult: ...
    async def screenshot(self, *, max_width: int = 1400, tab_id: str | None = None) -> Capture: ...
    def set_submit_policy(self, allowed_origins: tuple[str, ...]) -> None: ...
    def blocked_submissions(self) -> tuple[dict[str, str], ...]: ...
    async def detach(self) -> None: ...  # desconecta CDP sin cerrar el navegador
    async def close(self) -> None: ...  # desconecta y cierra el navegador propio


# --- Archivos (dentro de espacios elegidos) --------------------------------


@dataclass(frozen=True, repr=False)
class FileEntry:
    rel: str  # ruta relativa al espacio, con «/»
    name: str
    is_dir: bool
    size: int
    mtime: float
    file_id: str  # volumen:índice, identidad estable del objeto

    def __repr__(self) -> str:
        return f"FileEntry(is_dir={self.is_dir}, size={self.size})"


@dataclass(frozen=True, repr=False)
class FileMove:
    """Registro suficiente para explicar y revertir un movimiento."""

    src_rel: str
    dst_rel: str
    file_id: str
    size: int
    is_dir: bool = False

    def __repr__(self) -> str:
        return f"FileMove(file_id={self.file_id!r})"


@dataclass(frozen=True, repr=False)
class FileWrite:
    rel: str
    sha256: str
    size: int
    created: bool
    previous_sha256: str | None = None

    def __repr__(self) -> str:
        return f"FileWrite(created={self.created}, size={self.size})"


@runtime_checkable
class FilesPort(Protocol):
    async def list_dir(self, root: str, rel: str = "", *, max_entries: int = 500) -> tuple[FileEntry, ...]: ...
    async def stat(self, root: str, rel: str) -> FileEntry: ...
    async def read_text(self, root: str, rel: str, *, max_bytes: int = 262_144) -> tuple[str, str, bool]: ...
    async def read_bytes(self, root: str, rel: str, *, max_bytes: int = 16_777_216) -> tuple[bytes, str, bool]: ...
    async def write_text(self, root: str, rel: str, text: str, *,
                         expected_sha256: str | None) -> FileWrite: ...
    async def mkdir(self, root: str, rel: str) -> bool: ...
    async def move(self, root: str, src_rel: str, dst_rel: str) -> FileMove: ...
    async def copy(self, root: str, src_rel: str, dst_rel: str) -> FileWrite: ...
    async def trash(self, root: str, rel: str) -> FileEntry: ...
    async def verify_move(self, root: str, move: FileMove) -> Literal["done", "not_done", "unknown"]: ...
    async def search(self, root: str, *, pattern: str | None = None, glob: str | None = None,
                     max_results: int = 200) -> tuple[dict[str, Any], ...]: ...
    async def close(self) -> None: ...


# --- Terminal y procesos ---------------------------------------------------


@dataclass(frozen=True, repr=False)
class CommandResult:
    exit_code: int | None
    timed_out: bool
    cancelled: bool
    duration_s: float
    stdout_tail: str
    stderr_tail: str
    truncated: bool
    pid: int | None = None

    @property
    def succeeded(self) -> bool:
        return self.exit_code == 0 and not self.timed_out and not self.cancelled

    def __repr__(self) -> str:
        return f"CommandResult(exit={self.exit_code}, timed_out={self.timed_out})"


@dataclass(frozen=True)
class ReadySpec:
    port: int | None = None
    url: str | None = None  # solo loopback
    log_regex: str | None = None


@dataclass(frozen=True, repr=False)
class ServiceInfo:
    service_id: str
    pid: int
    running: bool
    ready: bool
    port: int | None = None
    url: str | None = None
    log_tail: str = field(default="", repr=False)
    exit_code: int | None = None
    label: str = ""
    # Puertos TCP en escucha de los procesos del propio servicio (su Job),
    # observados por el sistema. `ports_observed=False` = el adaptador no pudo
    # mirarlos: entonces nadie puede afirmar que un puerto es de este servicio.
    listening_ports: tuple[int, ...] = ()
    ports_observed: bool = False

    def __repr__(self) -> str:
        return f"ServiceInfo(id={self.service_id!r}, running={self.running}, ready={self.ready})"


@runtime_checkable
class TerminalPort(Protocol):
    async def run(self, command: str, *, cwd: str, timeout_s: float,
                  shell: Literal["powershell", "cmd", "none"] = "powershell",
                  max_output_bytes: int = 262_144, owner: str = "") -> CommandResult: ...
    async def start_service(self, command: str, *, cwd: str, ready: ReadySpec, timeout_s: float,
                            shell: Literal["powershell", "cmd", "none"] = "powershell",
                            owner: str = "", label: str = "") -> ServiceInfo: ...
    async def service(self, service_id: str) -> ServiceInfo: ...
    async def services(self, owner: str | None = None) -> tuple[ServiceInfo, ...]: ...
    async def stop_service(self, service_id: str) -> bool: ...
    async def stop_owned(self, owner: str) -> int: ...
    async def http_check(self, url: str, *, timeout_s: float = 10.0) -> dict[str, Any]: ...
    async def close(self) -> None: ...


Spawn = Callable[[Awaitable[Any]], Any]
