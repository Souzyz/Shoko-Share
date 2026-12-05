"""Registro cerrado de herramientas de Manos.

Cada herramienta declara: nombre estable, ruta, parámetros tipados, si es de
solo lectura, si ocupa el escritorio visible (y por tanto se pausa ante la
intervención del usuario) y un plazo. Un nombre que no está aquí no existe: la
acción se descarta antes de la política y de cualquier efecto.

Los parámetros que nombran ventanas usan etiquetas de la tarea («v1», «v2»)
y los elementos usan referencias de la última observación; nunca HWND ni
rutas absolutas inventadas por el modelo.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from asuna.hands.models import ActionRequest, HandsError, Route

_F = ConfigDict(extra="forbid", frozen=True)


class _NoParams(BaseModel):
    model_config = _F


# --- escritorio ------------------------------------------------------------
class OpenApp(BaseModel):
    model_config = _F
    app: str = Field(min_length=2, max_length=40)
    folder: str | None = Field(default=None, max_length=400)  # explorador / editor


class WindowRef(BaseModel):
    model_config = _F
    window: str = Field(pattern=r"^v\d{1,4}$")


class SpotifySearch(WindowRef):
    query: str = Field(min_length=1, max_length=240)


class CheckFolder(WindowRef):
    workspace: int = Field(default=1, ge=1, le=20)
    path: str = Field(default="", max_length=1000)


class SpotifyPlay(WindowRef):
    result: int | None = Field(default=None, ge=1, le=5)


class Place(BaseModel):
    model_config = _F
    window: str = Field(pattern=r"^v\d{1,4}$")
    monitor: int | None = Field(default=None, ge=1, le=8)
    state: Literal["normal", "maximized", "minimized"] | None = None
    region: Literal["full", "left", "right", "top", "bottom", "center"] | None = None


class ElementRef(BaseModel):
    model_config = _F
    window: str = Field(pattern=r"^v\d{1,4}$")
    element: str = Field(pattern=r"^e\d{1,12}\.\d{1,6}$")


class SetValue(ElementRef):
    text: str = Field(max_length=20_000)


class Expand(ElementRef):
    expand: bool = Field(default=True, strict=True)


class ClickElement(ElementRef):
    double: bool = Field(default=False, strict=True)


class TypeText(BaseModel):
    model_config = _F
    window: str = Field(pattern=r"^v\d{1,4}$")
    element: str | None = Field(default=None, pattern=r"^e\d{1,12}\.\d{1,6}$")
    text: str = Field(min_length=1, max_length=20_000)


class Keys(BaseModel):
    model_config = _F
    window: str = Field(pattern=r"^v\d{1,4}$")
    keys: tuple[str, ...] = Field(min_length=1, max_length=10)


class Locate(BaseModel):
    model_config = _F
    window: str = Field(pattern=r"^v\d{1,4}$")
    description: str = Field(min_length=2, max_length=200)


class ClickPoint(BaseModel):
    model_config = _F
    window: str = Field(pattern=r"^v\d{1,4}$")
    capture: str = Field(min_length=4, max_length=64)
    x: int = Field(ge=0)
    y: int = Field(ge=0)


# --- navegador -------------------------------------------------------------
class BrowserOpen(BaseModel):
    model_config = _F
    url: str | None = Field(default=None, max_length=2000)


class Navigate(BaseModel):
    model_config = _F
    url: str = Field(min_length=4, max_length=2000)


class Search(BaseModel):
    model_config = _F
    query: str = Field(min_length=1, max_length=400)


class WebTab(BaseModel):
    model_config = _F
    tab: str = Field(pattern=r"^t\d{1,4}$")


class WebHistory(BaseModel):
    model_config = _F
    direction: Literal["back", "forward"]


class WebDialogReply(BaseModel):
    model_config = _F
    dialog_id: str = Field(pattern=r"^[0-9a-f]{32}$")


class WebRef(BaseModel):
    model_config = _F
    element: str = Field(pattern=r"^w\d{1,12}\.\d{1,6}$")


class WebFill(WebRef):
    text: str = Field(max_length=5000)


class WebSelect(WebRef):
    option: str = Field(min_length=1, max_length=200)


class WebUpload(WebRef):
    workspace: int = Field(default=1, ge=1, le=20)
    path: str = Field(min_length=1, max_length=1000)
    expected_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class WebPress(BaseModel):
    model_config = _F
    key: Literal["Enter", "Tab", "Escape", "ArrowDown", "ArrowUp", "Backspace"]
    element: str | None = Field(default=None, pattern=r"^w\d{1,12}\.\d{1,6}$")


class WebRead(BaseModel):
    model_config = _F
    element: str | None = Field(default=None, pattern=r"^w\d{1,12}\.\d{1,6}$")


class WebDownload(BaseModel):
    model_config = _F
    element: str | None = Field(default=None, pattern=r"^w\d{1,12}\.\d{1,6}$")
    url: str | None = Field(default=None, max_length=2000)


class WebDocument(BaseModel):
    model_config = _F
    page: int | None = Field(default=None, ge=1, le=1000)


# --- archivos y código -----------------------------------------------------
class FilePath(BaseModel):
    model_config = _F
    workspace: int = Field(default=1, ge=1, le=20)
    path: str = Field(default="", max_length=1000)


class FileSearch(BaseModel):
    model_config = _F
    workspace: int = Field(default=1, ge=1, le=20)
    pattern: str | None = Field(default=None, max_length=200)
    glob: str | None = Field(default=None, max_length=200)


class FileDescribe(FilePath):
    expected_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    page: int | None = Field(default=None, ge=1, le=500)


class FileMove(BaseModel):
    model_config = _F
    workspace: int = Field(default=1, ge=1, le=20)
    src: str = Field(min_length=1, max_length=1000)
    dst: str = Field(min_length=1, max_length=1000)


class MoveCheck(BaseModel):
    model_config = _F
    workspace: int = Field(default=1, ge=1, le=20)
    src: str = Field(min_length=1, max_length=1000)
    dst: str = Field(min_length=1, max_length=1000)
    file_id: str = Field(min_length=1, max_length=80)
    size: int = Field(default=0, ge=0)
    is_dir: bool = False


class FileRename(BaseModel):
    model_config = _F
    workspace: int = Field(default=1, ge=1, le=20)
    path: str = Field(min_length=1, max_length=1000)
    new_name: str = Field(min_length=1, max_length=255)


class FileWrite(BaseModel):
    model_config = _F
    workspace: int = Field(default=1, ge=1, le=20)
    path: str = Field(min_length=1, max_length=1000)
    text: str = Field(max_length=524_288)
    expected_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class CodeEdit(BaseModel):
    model_config = _F
    workspace: int = Field(default=1, ge=1, le=20)
    path: str = Field(min_length=1, max_length=1000)
    old: str = Field(min_length=1, max_length=20_000)
    new: str = Field(max_length=20_000)


# --- terminal ----------------------------------------------------------------
class ShellRun(BaseModel):
    model_config = _F
    workspace: int = Field(default=1, ge=1, le=20)
    command: str = Field(min_length=1, max_length=4000)
    timeout_s: int | None = Field(default=None, ge=1, le=7200)
    subdir: str = Field(default="", max_length=400)


class ServiceStart(BaseModel):
    model_config = _F
    workspace: int = Field(default=1, ge=1, le=20)
    command: str = Field(min_length=1, max_length=4000)
    port: int | None = Field(default=None, ge=1, le=65535)
    url: str | None = Field(default=None, max_length=500)
    log_regex: str | None = Field(default=None, max_length=200)
    subdir: str = Field(default="", max_length=400)


class ServiceRef(BaseModel):
    model_config = _F
    service: str = Field(min_length=4, max_length=64)


class HttpCheck(BaseModel):
    model_config = _F
    url: str = Field(min_length=8, max_length=500)


# --- meta --------------------------------------------------------------------
class Done(BaseModel):
    model_config = _F
    summary: str = Field(default="", max_length=600)


class NeedHelp(BaseModel):
    model_config = _F
    question: str = Field(min_length=2, max_length=600)


@dataclass(frozen=True)
class ToolSpec:
    name: str
    route: Route | Literal["meta"]
    params: type[BaseModel]
    description: str  # para el planificador (inglés/español neutro)
    read_only: bool = False
    desktop_input: bool = False  # ocupa el escritorio visible (teclado/ratón/foco)
    timeout_s: float = 30.0


_SPECS: tuple[ToolSpec, ...] = (
    ToolSpec("desktop.monitors", "desktop", _NoParams, "List monitors (index 1 = primary).", read_only=True, timeout_s=10),
    ToolSpec("desktop.windows", "desktop", _NoParams, "List visible top-level windows with task labels v1, v2…", read_only=True, timeout_s=15),
    ToolSpec("desktop.open_app", "desktop", OpenApp, "Open an app from the catalog by id and wait for its window.", timeout_s=40),
    ToolSpec("desktop.check_folder", "desktop", CheckFolder, "Verify the exact authorized folder shown by Explorer or VS Code.", read_only=True, timeout_s=25),
    ToolSpec("desktop.focus", "desktop", WindowRef, "Bring a window to the foreground.", desktop_input=True, timeout_s=10),
    ToolSpec("desktop.place", "desktop", Place, "Move/resize/maximize/minimize a window, optionally onto a monitor.", timeout_s=15),
    ToolSpec("desktop.snapshot", "desktop", WindowRef, "Read the accessibility tree of a window (element refs e<epoch>.<n>).", read_only=True, timeout_s=25),
    ToolSpec("desktop.read", "desktop", ElementRef, "Read the text/value of an element.", read_only=True, timeout_s=15),
    ToolSpec("desktop.set_value", "desktop", SetValue, "Replace the value of an editable element (no keyboard).", timeout_s=15),
    ToolSpec("desktop.type", "desktop", TypeText, "Type text into a window (keyboard; visible desktop).", desktop_input=True, timeout_s=180),
    ToolSpec("desktop.keys", "desktop", Keys, "Press key chords in a window, e.g. ctrl+s.", desktop_input=True, timeout_s=15),
    ToolSpec("desktop.invoke", "desktop", ElementRef, "Press a button/menu item via accessibility (no mouse).", timeout_s=15),
    ToolSpec("desktop.toggle", "desktop", ElementRef, "Toggle a checkbox via accessibility.", timeout_s=15),
    ToolSpec("desktop.select", "desktop", ElementRef, "Select an observed list item, tree item, tab or radio button with selectionitem support. Replaces the selection in its container; verifies selected state.", timeout_s=15),
    ToolSpec("desktop.expand", "desktop", Expand, "Expand (expand=true) or collapse (false) an observed control with expandcollapse support; then snapshot to find its children.", timeout_s=15),
    ToolSpec("desktop.click", "desktop", ClickElement, "Click an observed element with the mouse (visible desktop). double=true sends a double click; observe its effect before continuing.", desktop_input=True, timeout_s=15),
    ToolSpec("desktop.locate", "desktop", Locate, "Screenshot a window and ask the vision model where something is.", read_only=True, timeout_s=180),
    ToolSpec("desktop.describe", "desktop", WindowRef, "Describe a fresh screenshot of an authorized window using the local vision model; read-only, no clicks.", read_only=True, timeout_s=180),
    ToolSpec("browser.describe", "browser", _NoParams, "Describe the rendered images and content visible in the selected shared tab using local vision. Fresh pixels, no image files saved; description is fallible.", read_only=True, timeout_s=180),
    ToolSpec("desktop.click_point", "desktop", ClickPoint, "Click a point found by desktop.locate in a fresh capture.", desktop_input=True, timeout_s=15),
    ToolSpec("desktop.close", "desktop", WindowRef, "Close a window (WM_CLOSE).", timeout_s=15),
    ToolSpec("spotify.status", "desktop", WindowRef, "Read the title and playback state shown by Spotify.", read_only=True, timeout_s=45),
    ToolSpec("spotify.search", "desktop", SpotifySearch, "Search Spotify songs; return up to five observed results.", desktop_input=True, timeout_s=90),
    ToolSpec("spotify.play", "desktop", SpotifyPlay, "Resume Spotify, or play result 1..5 from this task's Spotify search. Verify title and progress.", desktop_input=True, timeout_s=90),
    ToolSpec("spotify.pause", "desktop", WindowRef, "Pause Spotify and verify its playback state.", desktop_input=True, timeout_s=45),
    ToolSpec("browser.open", "browser", BrowserOpen, "Open Shoko's own browser (dedicated profile), optionally at a URL.", timeout_s=45),
    ToolSpec("browser.navigate", "browser", Navigate, "Navigate the current tab to an http(s) URL.", timeout_s=45),
    ToolSpec("browser.tabs", "browser", _NoParams, "List shared browser tabs with task labels t1, t2. Other personal tabs are not accessible.", read_only=True),
    ToolSpec("browser.new_tab", "browser", BrowserOpen, "Create a guarded tab, optionally navigate to a URL, and select it.", timeout_s=45),
    ToolSpec("browser.switch_tab", "browser", WebTab, "Select an observed shared tab for subsequent browser actions without changing desktop focus."),
    ToolSpec("browser.close_tab", "browser", WebTab, "Close a tab created by this task. Existing user tabs cannot be closed."),
    ToolSpec("browser.history", "browser", WebHistory, "Go back or forward within the selected tab.", timeout_s=45),
    ToolSpec("browser.search", "browser", Search, "Search the web in Shoko's browser.", timeout_s=45),
    ToolSpec("browser.snapshot", "browser", _NoParams, "Read the page's interactive elements (refs w<epoch>.<n>).", read_only=True, timeout_s=30),
    ToolSpec("browser.click", "browser", WebRef, "Click a page element.", timeout_s=30),
    ToolSpec("browser.respond_dialog", "browser", WebDialogReply, "Deliver the user's pending dialog response. Only the core can authorize this action.", timeout_s=10),
    ToolSpec("browser.fill", "browser", WebFill, "Fill a text field (never passwords).", timeout_s=20),
    ToolSpec("browser.upload", "browser", WebUpload, "Attach one inspected workspace file (up to 16 MiB) to an observed file input. Requires the exact SHA-256 from files.inspect and approval for exposing the file to this page.", timeout_s=60),
    ToolSpec("browser.select", "browser", WebSelect, "Choose an option in a select box.", timeout_s=20),
    ToolSpec("browser.press", "browser", WebPress, "Press a key in the page.", timeout_s=20),
    ToolSpec("browser.read", "browser", WebRead, "Read page or element text, including a fresh PDF copy when the tab is a PDF viewer (untrusted data).", read_only=True, timeout_s=180),
    ToolSpec("browser.read_document", "browser", WebDocument, "Read a fresh copy of the PDF shown in the selected tab, optionally one page. Local extraction; no saved file or model-provided URL.", read_only=True, timeout_s=180),
    ToolSpec("browser.download", "browser", WebDownload, "Download a file into the authorized downloads folder.", timeout_s=180),
    ToolSpec("files.list", "files", FilePath, "List a folder inside a workspace.", read_only=True, timeout_s=20),
    ToolSpec("files.read", "files", FilePath, "Read a text file inside a workspace.", read_only=True, timeout_s=20),
    ToolSpec("files.inspect", "files", FilePath, "Read file size and SHA-256 inside a workspace before attachment; no text decoding.", read_only=True, timeout_s=30),
    ToolSpec("files.describe", "files", FileDescribe, "Read a chosen text/PDF file or describe an image locally. An expected hash pins a previous reference.", read_only=True, timeout_s=180),
    ToolSpec("files.search", "files", FileSearch, "Search files by glob or text inside a workspace.", read_only=True, timeout_s=60),
    ToolSpec("files.mkdir", "files", FilePath, "Create a folder inside a workspace.", timeout_s=15),
    ToolSpec("files.move", "files", FileMove, "Move a file/folder inside a workspace (never overwrites).", timeout_s=30),
    ToolSpec("files.rename", "files", FileRename, "Rename a file/folder (never overwrites).", timeout_s=30),
    ToolSpec("files.copy", "files", FileMove, "Copy a file inside a workspace (never overwrites).", timeout_s=60),
    ToolSpec("files.write", "files", FileWrite, "Create a file, or replace one whose sha256 you read.", timeout_s=30),
    ToolSpec("files.trash", "files", FilePath, "Send to the Recycle Bin (only when the task allows deleting).", timeout_s=60),
    ToolSpec("files.check_move", "files", MoveCheck, "Check whether a recorded move is still in place (by identity).",
             read_only=True, timeout_s=20),
    ToolSpec("code.edit", "files", CodeEdit, "Replace an exact snippet in a project file (read it first).", timeout_s=30),
    ToolSpec("shell.run", "terminal", ShellRun, "Run a finite command in a workspace (PowerShell).", timeout_s=7300),
    ToolSpec("shell.start_service", "terminal", ServiceStart, "Start a long-running server and wait until it is ready.", timeout_s=960),
    ToolSpec("shell.stop_service", "terminal", ServiceRef, "Stop a server started by this task.", timeout_s=30),
    ToolSpec("shell.service_info", "terminal", ServiceRef,
             "Status of a server started by this task, with the ports its own processes listen on.",
             read_only=True, timeout_s=15),
    ToolSpec("http.check", "terminal", HttpCheck, "GET a local (loopback) URL and report status/title.", read_only=True, timeout_s=20),
    ToolSpec("task.done", "meta", Done, "Finish: the goal is achieved and verified by previous steps.", read_only=True),
    ToolSpec("task.need_help", "meta", NeedHelp, "Stop and ask el usuario a concrete question.", read_only=True),
)

REGISTRY: dict[str, ToolSpec] = {spec.name: spec for spec in _SPECS}


def validate(action: ActionRequest) -> tuple[ToolSpec, BaseModel]:
    """Herramienta registrada + parámetros válidos, o `invalid_args`."""
    spec = REGISTRY.get(action.tool)
    if spec is None:
        raise HandsError("invalid_args", "herramienta no registrada")
    try:
        params = spec.params.model_validate(action.params)
    except ValidationError as error:
        # Solo NOMBRES de campo y tipo de error (sin valores): el planificador
        # puede corregirse sin que el diario guarde lo que propuso.
        fields = sorted({".".join(str(p) for p in e.get("loc", ())) + ":" + str(e.get("type", ""))
                         for e in error.errors()})[:6]
        raise HandsError("invalid_args", "parámetros inválidos",
                         detail={"errors": len(error.errors()), "fields": fields}) from None
    return spec, params


def tools_for_routes(routes: tuple[str, ...]) -> tuple[ToolSpec, ...]:
    return tuple(s for s in _SPECS if s.route in routes or s.route == "meta")


def describe_tools(routes: tuple[str, ...]) -> list[dict[str, Any]]:
    """Descripción compacta para el planificador (sin datos del usuario)."""
    out = []
    for spec in tools_for_routes(routes):
        fields = {name: (f.annotation.__name__ if hasattr(f.annotation, "__name__") else str(f.annotation))
                  for name, f in spec.params.model_fields.items()}
        out.append({"tool": spec.name, "does": spec.description, "params": fields})
    return out
