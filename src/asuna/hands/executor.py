"""Ejecutor de Manos: traduce una acción validada en llamadas a los puertos y
devuelve un `ActionOutcome` que separa lo intentado de lo comprobado.

- Cada acción sobre una ventana vuelve a observar su identidad (HWND + PID)
  justo antes del efecto; el anfitrión la revalida otra vez al actuar.
- Una acción cuyo efecto no se puede leer de forma genérica (teclas, clics,
  botones) queda `UNCERTAIN` salvo que quien la pide aporte una comprobación.
- Las lecturas son `OBSERVED` y sus datos (títulos, textos, salidas) se
  marcan como no confiables para el planificador.
"""

from __future__ import annotations

import asyncio
import difflib
import hashlib
import ntpath
import re
from pathlib import Path
import tempfile
import time
from dataclasses import dataclass, field, replace
from typing import Any, Awaitable, Callable
from urllib.parse import quote_plus, urlsplit

from pydantic import BaseModel

from asuna.hands import catalog
from asuna.hands.journal import redact_text
from asuna.hands.models import (
    ActionOutcome, Capture, HandsError, MonitorInfo, Rect, StepStatus, TaskScope,
    UiSnapshot, WindowInfo,
)
from asuna.hands.policy import submit_origins, path_inside
from asuna.hands.ports import (
    BrowserPort, DesktopPort, DownloadResult, FilesPort, PageInfo, ReadySpec, TerminalPort, WebElement,
    WebSnapshot, WindowMatch,
)
from asuna.hands.sensitive import is_secret_file
from asuna.hands.tools import ToolSpec

# Localizador visual: captura → (x, y, confianza) en coordenadas de la captura.
VisionLocate = Callable[[Capture, str], Awaitable[tuple[int, int, float] | None]]
VisionDescribe = Callable[[Capture], Awaitable[str | None]]

_ELEMENT_ROLES_FOR_MODEL = frozenset({
    "button", "edit", "document", "checkbox", "combobox", "list", "listitem", "menuitem",
    "radiobutton", "tab", "tabitem", "hyperlink", "text", "tree", "treeitem", "menu",
    "splitbutton", "slider", "spinner", "dataitem",
})


@dataclass
class TaskContext:
    """Estado vivo de UNA tarea (no se persiste; se reconstruye observando)."""

    task_id: str
    scope: TaskScope
    windows: dict[str, WindowInfo] = field(default_factory=dict)
    app_windows: dict[str, set[str]] = field(default_factory=dict)  # core-resolved catalog app -> exact labels
    task_pids: set[int] = field(default_factory=set)
    task_hwnds: set[int] = field(default_factory=set)  # ventanas que abrió ESTA tarea
    snapshots: dict[str, UiSnapshot] = field(default_factory=dict)
    web: WebSnapshot | None = None
    page: PageInfo | None = None
    pages: dict[str, PageInfo] = field(default_factory=dict)
    required_page: PageInfo | None = None
    last_download: DownloadResult | None = None
    dialog_response: tuple[str, bool, str] | None = field(default=None, repr=False)
    tabs: dict[str, str] = field(default_factory=dict)  # task label -> port identity
    created_tabs: set[str] = field(default_factory=set)
    reads: dict[tuple[int, str], str] = field(default_factory=dict)  # (ws, rel) -> sha
    services: dict[str, dict[str, Any]] = field(default_factory=dict)
    captures: dict[str, tuple[str, Capture]] = field(default_factory=dict)  # id -> (label, captura)
    monitors: tuple[MonitorInfo, ...] = ()
    spotify: dict[str, Any] = field(default_factory=dict)
    _next: int = 1
    goal: str = field(default="", repr=False)
    observation_question: str = field(default="", repr=False)

    def label_for(self, info: WindowInfo) -> str:
        for label, known in self.windows.items():
            if known.hwnd == info.hwnd and known.pid == info.pid:
                self.windows[label] = info
                return label
        label = f"v{self._next}"
        self._next += 1
        self.windows[label] = info
        return label

    def window(self, label: str) -> WindowInfo:
        info = self.windows.get(label)
        if info is None:
            raise HandsError("not_found", "esa ventana no se ha observado en esta tarea")
        return info


def _norm_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _ok(status: StepStatus, summary: str, **kw) -> ActionOutcome:
    return ActionOutcome(status=status, attempted=status not in (StepStatus.OBSERVED,),
                         summary=summary[:400], **kw)


def _observed(summary: str, observation: dict | None = None, **kw) -> ActionOutcome:
    return ActionOutcome(status=StepStatus.OBSERVED, attempted=False, summary=summary[:400],
                         observation=observation, **kw)


def region_rect(work: Rect, region: str | None) -> Rect | None:
    if region in (None, "full"):
        return None if region is None else work
    w, h = work.width, work.height
    if region == "left":
        return Rect(work.left, work.top, work.left + w // 2, work.bottom)
    if region == "right":
        return Rect(work.left + w // 2, work.top, work.right, work.bottom)
    if region == "top":
        return Rect(work.left, work.top, work.right, work.top + h // 2)
    if region == "bottom":
        return Rect(work.left, work.top + h // 2, work.right, work.bottom)
    if region == "center":
        cw, ch = w * 2 // 3, h * 2 // 3
        left, top = work.left + (w - cw) // 2, work.top + (h - ch) // 2
        return Rect(left, top, left + cw, top + ch)
    return None


def compact_snapshot(snapshot: UiSnapshot, limit: int = 120) -> list[dict[str, Any]]:
    out = []
    for el in snapshot.elements:
        if el.role not in _ELEMENT_ROLES_FOR_MODEL and not el.name:
            continue
        item: dict[str, Any] = {"ref": el.ref, "role": el.role, "name": el.name[:80]}
        if el.parent:
            item["parent"] = el.parent
        if el.value:
            item["value"] = el.value[:120]
        if not el.enabled:
            item["disabled"] = True
        if el.toggle_state is not None:
            item["toggle_state"] = el.toggle_state
        if el.selected is not None:
            item["selected"] = el.selected
        if el.expand_state is not None:
            item["expand_state"] = el.expand_state
        if el.patterns:
            item["can"] = [p for p in el.patterns if p in ("invoke", "value", "toggle", "text", "selectionitem", "expandcollapse")]
        out.append(item)
        if len(out) >= limit:
            break
    return out


def compact_web(snapshot: WebSnapshot, limit: int = 120) -> list[dict[str, Any]]:
    out = []
    for el in snapshot.elements[:limit]:
        item: dict[str, Any] = {"ref": el.ref, "role": el.role, "name": el.name[:80]}
        if el.frame_id:
            item["frame"] = el.frame_id
            item["frame_origin"] = el.frame_origin
        if el.editable:
            item["editable"] = True
        if el.value is not None and not el.is_password:
            item["value_sha256"] = hashlib.sha256(el.value.encode("utf-8")).hexdigest()
        if el.value and not el.is_password:
            item["value"] = el.value[:80]
        if el.href:
            item["href"] = el.href[:120]
        if el.is_password:
            item["password"] = True
        if el.disabled:
            item["disabled"] = True
        if el.input_type == "file":
            item["file_input"] = True
        out.append(item)
    return out


class Executor:
    def __init__(self, *, desktop: DesktopPort | None = None, browser: BrowserPort | None = None,
                 files: FilesPort | None = None, terminal: TerminalPort | None = None,
                 vision: VisionLocate | None = None, describe_vision: VisionDescribe | None = None,
                 search_url: str = "https://duckduckgo.com/?q={q}",
                 command_timeout_s: int = 600, service_timeout_s: int = 90) -> None:
        self.desktop = desktop
        self.browser = browser
        self.files = files
        self.terminal = terminal
        self.vision = vision
        self.describe_vision = describe_vision
        self._search_url = search_url
        self._command_timeout = command_timeout_s
        self._service_timeout = service_timeout_s

    @property
    def command_timeout_s(self) -> int:
        return self._command_timeout

    async def prepare(self, ctx: TaskContext, spec: ToolSpec, params: BaseModel) -> dict[str, Any] | None:
        """Identidad previa al efecto, para el diario: con ella, tras una caída
        o un resultado incierto, se comprueba (o deshace) sin repetir nada.
        Solo lectura; si no se puede observar, el paso sigue sin ella."""
        if spec.name not in ("files.move", "files.rename") or self.files is None:
            return None
        src = params.path if spec.name == "files.rename" else params.src
        if spec.name == "files.rename":
            parent = ntpath.dirname(params.path.replace("/", "\\")).replace("\\", "/")
            dst = f"{parent}/{params.new_name}" if parent else params.new_name
        else:
            dst = params.dst
        try:
            entry = await self.files.stat(self._root(ctx, params.workspace), src)
        except HandsError:
            return None
        return {"workspace": params.workspace, "src": src.replace("\\", "/"), "dst": dst.replace("\\", "/"),
                "file_id": entry.file_id, "size": entry.size, "is_dir": entry.is_dir}

    # --- objetivos para la política ---------------------------------------
    async def observe_window(self, ctx: TaskContext, label: str) -> WindowInfo:
        """Identidad FRESCA de una ventana etiquetada (antes de la política)."""
        known = ctx.window(label)
        port = self._need(self.desktop, "host_unavailable")
        fresh = await port.window_info(known.hwnd)
        from asuna.hands.context import same_window
        if not same_window(known, fresh):
            raise HandsError("target_changed", "la ventana ya no pertenece al mismo proceso")
        if fresh.protected:
            raise HandsError("protected_target", "esa ventana está protegida")
        ctx.windows[label] = fresh
        return fresh

    @staticmethod
    def element_window(ctx: TaskContext, label: str, ref: str) -> WindowInfo:
        """Ventana dueña de `ref`: el elemento tiene que salir de la ÚLTIMA
        instantánea de ESA ventana. Un elemento observado en otra ventana no
        hereda la aprobación ni la política de esta."""
        info = ctx.window(label)
        snap = ctx.snapshots.get(label)
        if snap is None or snap.hwnd != info.hwnd or not any(el.ref == ref for el in snap.elements):
            raise HandsError("target_changed", "ese elemento no pertenece a la última observación de esa ventana")
        return info

    def web_element(self, ctx: TaskContext, ref: str) -> WebElement | None:
        if ctx.web is None:
            return None
        for el in ctx.web.elements:
            if el.ref == ref:
                return el
        return None

    @staticmethod
    def _need(port, code: str):
        if port is None:
            raise HandsError(code, "ruta no disponible en esta máquina")
        return port

    # --- despacho -----------------------------------------------------------
    async def execute(self, ctx: TaskContext, spec: ToolSpec, params: BaseModel) -> ActionOutcome:
        handler = getattr(self, "_" + spec.name.replace(".", "_"), None)
        if handler is None:
            raise HandsError("unsupported", "herramienta sin ejecutor")
        return await handler(ctx, params)

    # --- escritorio -----------------------------------------------------------
    async def _desktop_monitors(self, ctx, params) -> ActionOutcome:
        port = self._need(self.desktop, "host_unavailable")
        ctx.monitors = await port.monitors()
        obs = [{"monitor": m.index, "primary": m.primary, "width": m.rect.width,
                "height": m.rect.height, "scale": m.scale} for m in ctx.monitors]
        return _observed(f"{len(obs)} monitor(es) observados", {"monitors": obs})

    async def _desktop_windows(self, ctx, params) -> ActionOutcome:
        port = self._need(self.desktop, "host_unavailable")
        wins = await port.windows(include_minimized=True)
        if not ctx.monitors:
            ctx.monitors = await port.monitors()
        obs = []
        for w in wins:
            if w.protected:
                continue
            label = ctx.label_for(w)
            obs.append({"window": label, "app": w.effective_process, "title": w.title[:80],
                        "monitor": w.monitor, "minimized": w.minimized, "maximized": w.maximized,
                        "foreground": w.foreground})
        return _observed(f"{len(obs)} ventana(s) visibles", {"windows": obs})

    async def _desktop_open_app(self, ctx, params) -> ActionOutcome:
        port = self._need(self.desktop, "host_unavailable")
        entry = catalog.by_id(params.app)
        if entry is None or entry.kind == "browser":
            raise HandsError("invalid_args", "aplicación fuera del catálogo")
        resolved = entry.resolve()
        if resolved is None:
            raise HandsError("not_found", "esa aplicación no está instalada en esta PC")
        path, args = resolved
        if params.folder:
            files = self._need(self.files, "unavailable_platform")
            root = next((w.root for w in ctx.scope.workspaces if path_inside(params.folder, w.root)), None)
            if root is None:
                raise HandsError("out_of_scope", "La carpeta no pertenece a la tarea.")
            rel = ntpath.relpath(params.folder, root)
            checked = await files.stat(root, "" if rel == "." else rel)
            if not checked.is_dir or getattr(checked, "reparse", False):
                raise HandsError("policy_denied", "La carpeta elegida no es un directorio directo.")
            if entry.app_id == "vscode":
                args = (*args, "--new-window")
            args = (*args, params.folder)
        existing = await port.windows(include_minimized=True)
        if entry.reuse_window:
            same_app = next((w for w in existing if not w.protected
                             and w.effective_process in entry.process_names), None)
            if same_app is not None:
                fresh = await port.focus(same_app.hwnd, same_app.pid)
                label = ctx.label_for(fresh)
                ctx.app_windows.setdefault(entry.app_id, set()).add(label)
                # Una ventana anterior nunca se convierte en propiedad de la tarea.
                return _ok(StepStatus.VERIFIED, f"«{entry.label}» ya estaba abierta; la traje al frente.",
                           observation={"window": label, "app": entry.app_id, "monitor": fresh.monitor,
                                        "reused": True})
        before = {w.hwnd for w in existing}
        pid = await port.launch(path, args)
        if pid not in {w.pid for w in existing}:
            ctx.task_pids.add(pid)
        match = WindowMatch(
            pids=(pid,), process_names=entry.process_names if entry.app_id != "sample" else (),
            class_names=entry.class_names, exclude_hwnds=tuple(before),
        )
        window = await port.wait_window(match, 30.0)
        if window is None:
            return ActionOutcome(status=StepStatus.UNCERTAIN, attempted=True,
                                 summary=f"Lancé «{entry.label}», pero no apareció su ventana a tiempo.",
                                 error_code="timeout", detail={"pid": pid})
        ctx.task_hwnds.add(window.hwnd)
        if window.process not in catalog.SHARED_HOST_PROCESSES and window.pid not in {w.pid for w in existing}:
            ctx.task_pids.add(window.pid)  # proceso propio de la tarea (no uno compartido)
        label = ctx.label_for(window)
        ctx.app_windows.setdefault(entry.app_id, set()).add(label)
        return _ok(StepStatus.VERIFIED, f"«{entry.label}» abierta; su ventana es {label}.",
                   detail={"pid": pid, "window_pid": window.pid, "process": window.process},
                   observation={"window": label, "app": entry.app_id, "monitor": window.monitor})

    async def _desktop_check_folder(self, ctx, params) -> ActionOutcome:
        files = self._need(self.files, "unavailable_platform")
        port = self._need(self.desktop, "host_unavailable")
        root = self._root(ctx, params.workspace)
        before = await files.stat(root, params.path)
        if not before.is_dir or getattr(before, "reparse", False):
            raise HandsError("policy_denied", "La carpeta elegida no es un directorio directo.")
        folder = ntpath.normpath(ntpath.join(root, params.path))
        deadline = time.monotonic() + 8
        while True:
            info = await self.observe_window(ctx, params.window)
            if info.effective_process == "explorer.exe":
                observed = await port.folder_path(info.hwnd, info.pid)
                matches = observed is not None and ntpath.normcase(ntpath.normpath(observed)) == ntpath.normcase(folder)
            elif info.effective_process == "code.exe":
                from asuna.hands.workspace_desktop import editor_shows_folder
                snapshot = await port.snapshot(info.hwnd, info.pid, max_nodes=1500, max_depth=30)
                matches = editor_shows_folder(snapshot, folder)
            else:
                raise HandsError("invalid_args", "Esa aplicación no muestra carpetas compatibles.")
            if matches or time.monotonic() >= deadline:
                break
            await asyncio.sleep(.25)
        await self.observe_window(ctx, params.window)
        after = await files.stat(root, params.path)
        if not matches or before.file_id != after.file_id or not after.is_dir or getattr(after, "reparse", False):
            raise HandsError("verification_failed", "Apareció la ventana, pero no pude comprobar la carpeta exacta.")
        return _ok(StepStatus.VERIFIED, "La ventana muestra la carpeta elegida; comprobé su ruta.",
                   observation={"window": params.window, "folder": folder})

    async def _desktop_focus(self, ctx, params) -> ActionOutcome:
        port = self._need(self.desktop, "host_unavailable")
        info = ctx.window(params.window)
        fresh = await port.focus(info.hwnd, info.pid)
        ctx.windows[params.window] = fresh
        return _ok(StepStatus.VERIFIED, f"{params.window} quedó en primer plano.")

    def _spotify_controller(self):
        from asuna.hands.spotify import SpotifyController
        return SpotifyController(self._need(self.desktop, "host_unavailable"))

    async def _spotify_status(self, ctx, params) -> ActionOutcome:
        state = await self._spotify_controller().status(ctx.window(params.window))
        obs = {k: v for k, v in state.items() if k != "button"}
        label = {"playing": "reproduciendo", "paused": "en pausa"}.get(state["state"], "sin estado comprobable")
        return _observed(f"Spotify muestra {label}: {state['title']} — {state['artist']}.", obs)

    async def _spotify_search(self, ctx, params) -> ActionOutcome:
        ctx.spotify.pop(params.window, None)
        found = await self._spotify_controller().search(ctx.window(params.window), params.query)
        ctx.spotify[params.window] = found
        return _ok(StepStatus.VERIFIED, "Búsqueda comprobada en Spotify.", observation={
            "results": [{"result": i, "title": t.title, "artist": t.artist} for i, t in enumerate(found.tracks, 1)]})

    async def _spotify_play(self, ctx, params) -> ActionOutcome:
        state = await self._spotify_controller().set_playback(ctx.window(params.window), playing=True,
                    search=ctx.spotify.get(params.window), index=params.result)
        obs = {k: v for k, v in state.items() if k != "button"}
        return _ok(StepStatus.VERIFIED, f"Spotify reproduce «{state['title']}» — {state['artist']}; comprobé que avanza.", observation=obs)

    async def _spotify_pause(self, ctx, params) -> ActionOutcome:
        state = await self._spotify_controller().set_playback(ctx.window(params.window), playing=False)
        obs = {k: v for k, v in state.items() if k != "button"}
        return _ok(StepStatus.VERIFIED, f"Spotify quedó en pausa: «{state['title']}» — {state['artist']}.", observation=obs)

    async def _desktop_place(self, ctx, params) -> ActionOutcome:
        port = self._need(self.desktop, "host_unavailable")
        info = ctx.window(params.window)
        monitors = ctx.monitors or await port.monitors()
        ctx.monitors = monitors
        if params.monitor is not None and not any(m.index == params.monitor for m in monitors):
            return ActionOutcome(status=StepStatus.FAILED, attempted=False, error_code="not_found",
                                 summary=f"No hay un monitor {params.monitor}; hay {len(monitors)}.")
        rect = None
        if params.region and params.region != "full":
            target = next((m for m in monitors if m.index == (params.monitor or info.monitor)), None)
            if target is not None:
                rect = region_rect(target.work, params.region)
        state = params.state or ("maximized" if params.region == "full" else None)
        if rect is not None and state is None:
            state = "normal"
        fresh = await port.place(info.hwnd, info.pid, rect=rect, state=state, monitor=params.monitor)
        ctx.windows[params.window] = fresh
        if params.monitor is not None and fresh.monitor != params.monitor:
            return ActionOutcome(status=StepStatus.FAILED, attempted=True, error_code="verification_failed",
                                 summary=f"{params.window} no quedó en el monitor {params.monitor}.")
        where = f" en el monitor {fresh.monitor}" if params.monitor else ""
        what = {"maximized": "maximizada", "minimized": "minimizada", "normal": "colocada"}.get(state or "normal", "colocada")
        return _ok(StepStatus.VERIFIED, f"{params.window} {what}{where}.",
                   detail={"rect": fresh.rect.to_list(), "monitor": fresh.monitor,
                           "maximized": fresh.maximized, "minimized": fresh.minimized},
                   reversal={"window": params.window, "rect": info.rect.to_list(),
                             "maximized": info.maximized, "minimized": info.minimized})

    async def _desktop_snapshot(self, ctx, params) -> ActionOutcome:
        port = self._need(self.desktop, "host_unavailable")
        info = ctx.window(params.window)
        snap = await port.snapshot(info.hwnd, info.pid)
        ctx.snapshots[params.window] = snap
        elements = compact_snapshot(snap)
        return _observed(f"{len(snap.elements)} elementos en {params.window}",
                         {"window": params.window, "elements": elements, "truncated": snap.truncated})

    async def _desktop_read(self, ctx, params) -> ActionOutcome:
        port = self._need(self.desktop, "host_unavailable")
        info = self.element_window(ctx, params.window, params.element)
        text, truncated = await port.read_text(params.element, hwnd=info.hwnd, expect_pid=info.pid)
        return _observed("texto leído", {"element": params.element, "text": text[:4000],
                                         "truncated": truncated or len(text) > 4000})

    async def _desktop_set_value(self, ctx, params) -> ActionOutcome:
        port = self._need(self.desktop, "host_unavailable")
        info = self.element_window(ctx, params.window, params.element)
        value = await port.set_value(params.element, params.text, hwnd=info.hwnd, expect_pid=info.pid)
        if _norm_newlines(value) == _norm_newlines(params.text):
            return _ok(StepStatus.VERIFIED, f"Valor escrito y comprobado en {params.window}.",
                       detail={"chars": len(params.text)})
        return ActionOutcome(status=StepStatus.FAILED, attempted=True, error_code="verification_failed",
                             summary="El valor leído después no coincide con el escrito.")

    async def _desktop_type(self, ctx, params) -> ActionOutcome:
        port = self._need(self.desktop, "host_unavailable")
        info = ctx.window(params.window)
        before = None
        if params.element:
            info = self.element_window(ctx, params.window, params.element)
            before, truncated = await port.read_text(params.element, hwnd=info.hwnd, expect_pid=info.pid)
            if truncated:
                raise HandsError("verification_failed", "no se pudo leer el contenido completo antes de escribir")
        try:
            sent = await port.type_text(info.hwnd, info.pid, params.text, ref=params.element, caret="end")
        except HandsError as error:
            sent = int(error.detail.get("sent", 0)) if error.detail else 0
            if error.code in ("user_input", "not_foreground", "stopped"):
                return ActionOutcome(
                    status=StepStatus.UNCERTAIN if sent else StepStatus.FAILED, attempted=bool(sent),
                    error_code=error.code, detail={"sent": sent, "total": len(params.text)},
                    summary=f"Escritura interrumpida ({sent} de {len(params.text)} caracteres enviados).")
            raise
        if params.element:
            after, truncated = await port.read_text(params.element, hwnd=info.hwnd, expect_pid=info.pid)
            if not truncated and _norm_newlines(after) == _norm_newlines(before or "") + _norm_newlines(params.text):
                return _ok(StepStatus.VERIFIED, f"Texto escrito y comprobado en {params.window}.",
                           detail={"sent": sent, "chars": len(params.text)})
            return ActionOutcome(status=StepStatus.FAILED, attempted=True, error_code="verification_failed",
                                 detail={"sent": sent},
                                 summary="Escribí el texto, pero al leer el campo no aparece completo.")
        return ActionOutcome(status=StepStatus.UNCERTAIN, attempted=True, detail={"sent": sent},
                             summary=f"Texto enviado a {params.window}; falta comprobarlo leyendo la ventana.")

    async def _desktop_keys(self, ctx, params) -> ActionOutcome:
        port = self._need(self.desktop, "host_unavailable")
        info = ctx.window(params.window)
        await port.keys(info.hwnd, info.pid, tuple(params.keys))
        return ActionOutcome(status=StepStatus.UNCERTAIN, attempted=True,
                             summary=f"Teclas enviadas a {params.window}; su efecto se comprueba observando.")

    async def _desktop_invoke(self, ctx, params) -> ActionOutcome:
        port = self._need(self.desktop, "host_unavailable")
        info = self.element_window(ctx, params.window, params.element)
        await port.invoke(params.element, hwnd=info.hwnd, expect_pid=info.pid)
        return ActionOutcome(status=StepStatus.UNCERTAIN, attempted=True,
                             summary="Botón activado; su efecto se comprueba observando.")

    async def _desktop_toggle(self, ctx, params) -> ActionOutcome:
        port = self._need(self.desktop, "host_unavailable")
        info = self.element_window(ctx, params.window, params.element)
        before = (await port.element(params.element, hwnd=info.hwnd, expect_pid=info.pid)).toggle_state
        state = await port.toggle(params.element, hwnd=info.hwnd, expect_pid=info.pid)
        if before is None or state not in ("on", "off", "indeterminate"):
            return ActionOutcome(status=StepStatus.UNCERTAIN, attempted=True, detail={"state": state},
                                 summary="Accioné la casilla, pero no pude leer su estado antes y después.")
        if state == before:
            # La aplicación ignoró el cambio: decir «cambiada» sería falso.
            return ActionOutcome(status=StepStatus.FAILED, attempted=True, error_code="verification_failed",
                                 detail={"state": state}, summary=f"La casilla sigue en «{state}»: no cambió.")
        return _ok(StepStatus.VERIFIED, f"Casilla cambiada de «{before}» a «{state}» y comprobada.",
                   detail={"state": state, "before": before})

    async def _desktop_click(self, ctx, params) -> ActionOutcome:
        port = self._need(self.desktop, "host_unavailable")
        info = ctx.window(params.window)
        if params.element:
            info = self.element_window(ctx, params.window, params.element)
        await port.click(info.hwnd, info.pid, ref=params.element, double=params.double)
        return ActionOutcome(status=StepStatus.UNCERTAIN, attempted=True,
                             summary=("Doble clic" if params.double else "Clic") + " hecho; su efecto se comprueba observando.")

    async def _desktop_select(self, ctx, params) -> ActionOutcome:
        return await self._desktop_pattern_state(ctx, params, "selectionitem", "selected", True)

    async def _desktop_expand(self, ctx, params) -> ActionOutcome:
        return await self._desktop_pattern_state(ctx, params, "expandcollapse", "expand_state",
                                                 "expanded" if params.expand else "collapsed")

    async def _desktop_pattern_state(self, ctx, params, pattern, attribute, expected) -> ActionOutcome:
        port = self._need(self.desktop, "host_unavailable")
        info = self.element_window(ctx, params.window, params.element)
        bound = {"hwnd": info.hwnd, "expect_pid": info.pid}
        before = await port.element(params.element, **bound)
        if pattern not in before.patterns or not before.enabled or before.is_password:
            raise HandsError("unsupported", "Ese control no admite la operación solicitada.")
        label = "Elemento seleccionado" if pattern == "selectionitem" else (
            "Control desplegado" if params.expand else "Control contraído")
        if getattr(before, attribute) == expected:
            return ActionOutcome(status=StepStatus.VERIFIED, attempted=False,
                                 summary=label + "; ya estaba en ese estado.", detail={attribute: expected})
        if pattern == "selectionitem":
            await port.select(params.element, **bound)
        else:
            await port.expand(params.element, params.expand, **bound)
        # Some UIA providers update asynchronously. Read the same live identity,
        # never infer success merely because the method returned without error.
        try:
            for attempt in range(7):
                fresh = await port.element(params.element, **bound)
                state = getattr(fresh, attribute)
                if state == expected:
                    return _ok(StepStatus.VERIFIED, label + " y comprobado.", detail={attribute: state})
                if attempt < 6:
                    await asyncio.sleep(.05)
        except HandsError as error:
            return ActionOutcome(status=StepStatus.UNCERTAIN, attempted=True, error_code=error.code,
                                 summary="Accioné el control, pero cambió antes de comprobar su estado.")
        return ActionOutcome(status=StepStatus.UNCERTAIN, attempted=True, error_code="verification_failed",
                             summary=("No comprobé la selección; tras observar de nuevo, prueba un clic sobre el elemento."
                                      if pattern == "selectionitem" else
                                      "No comprobé el despliegue; tras observar de nuevo, un árbol puede admitir doble clic."),
                             detail={attribute: state})

    async def _desktop_locate(self, ctx, params) -> ActionOutcome:
        port = self._need(self.desktop, "host_unavailable")
        if self.vision is None:
            raise HandsError("unsupported", "no hay un modelo con visión disponible")
        info = ctx.window(params.window)
        capture = await port.capture(hwnd=info.hwnd, max_width=1280)
        ctx.captures[capture.capture_id] = (params.window, capture)
        found = await self.vision(capture, params.description)
        if found is None:
            return _observed("No encontré eso en la captura.", {"found": False, "capture": capture.capture_id})
        x, y, confidence = found
        # Coordenadas de la captura → píxeles físicos del escritorio.
        sx = capture.rect.width / max(1, capture.width)
        sy = capture.rect.height / max(1, capture.height)
        px, py = capture.rect.left + int(x * sx), capture.rect.top + int(y * sy)
        return _observed("Posición estimada en una captura nueva.",
                         {"found": True, "capture": capture.capture_id, "x": px, "y": py,
                          "confidence": round(confidence, 2)})

    async def _desktop_describe(self, ctx, params) -> ActionOutcome:
        port = self._need(self.desktop, "host_unavailable")
        if self.describe_vision is None:
            raise HandsError("unsupported", "El modelo local no tiene visión disponible ahora.")
        info = ctx.window(params.window)
        capture = await port.capture(hwnd=info.hwnd, max_width=1280)
        fresh = await port.window_info(info.hwnd)
        from asuna.hands.context import same_window
        if not same_window(info, fresh) or fresh.protected or not fresh.visible or fresh.minimized:
            raise HandsError("target_changed", "La ventana cambió; descarté la captura sin interpretarla.")
        ctx.windows[params.window] = fresh
        description = await self.describe_vision(replace(capture, question=(ctx.observation_question or ctx.goal)[:2000]))
        if not description:
            raise HandsError("verification_failed", "No pude interpretar la captura de la ventana.")
        # Captura efímera, nunca en el diario ni habilitada para clics posteriores.
        safe = redact_text(description[:1800])
        return _observed("Captura interpretada por el modelo local; descripción falible.",
                         {"description": safe, "source": "local_vision", "width": capture.width,
                          "height": capture.height})

    async def _desktop_click_point(self, ctx, params) -> ActionOutcome:
        port = self._need(self.desktop, "host_unavailable")
        info = ctx.window(params.window)
        known = ctx.captures.get(params.capture)
        if known is None or known[0] != params.window:
            raise HandsError("target_changed", "esa captura no es de esta ventana o ya no existe")
        await port.click(info.hwnd, info.pid, point=(params.x, params.y), capture_id=params.capture)
        return ActionOutcome(status=StepStatus.UNCERTAIN, attempted=True,
                             summary="Clic visual hecho; su efecto se comprueba observando.")

    async def _desktop_close(self, ctx, params) -> ActionOutcome:
        port = self._need(self.desktop, "host_unavailable")
        info = ctx.window(params.window)
        closed = await port.close_window(info.hwnd, info.pid)
        if closed:
            ctx.windows.pop(params.window, None)
            return _ok(StepStatus.VERIFIED, f"{params.window} cerrada.")
        return ActionOutcome(status=StepStatus.FAILED, attempted=True, error_code="verification_failed",
                             summary=f"{params.window} sigue abierta (quizá pide guardar).")

    # --- navegador -------------------------------------------------------------
    async def _page_obs(self, page) -> dict[str, Any]:
        return {"url": page.url[:300], "title": page.title[:120]}

    def _browser(self, ctx: TaskContext) -> BrowserPort:
        """Puerto del navegador con el guardián de envíos armado para ESTA
        tarea: solo los orígenes de la propuesta y los que el usuario aprobó."""
        port = self._need(self.browser, "browser_unavailable")
        port.set_submit_policy(submit_origins(ctx.scope))
        return port

    async def _browser_open(self, ctx, params) -> ActionOutcome:
        port = self._browser(ctx)
        page = await port.ensure(visible=True)
        if params.url:
            page = await port.navigate(params.url)
            ctx.page = page
            return self._nav_outcome(params.url, page)
        ctx.page = page
        label = "Tu pestaña está conectada con Shoko." if getattr(port, "personal", False) else "Navegador de Shoko abierto."
        return _ok(StepStatus.VERIFIED, label, observation={"page": await self._page_obs(page)})

    def _nav_outcome(self, url: str, page) -> ActionOutcome:
        want = (urlsplit(url).hostname or "").casefold().removeprefix("www.")
        got = (urlsplit(page.url).hostname or "").casefold().removeprefix("www.")
        obs = {"page": {"url": page.url[:300], "title": page.title[:120]}}
        if want and (got == want or got.endswith("." + want) or want.endswith("." + got)):
            return _ok(StepStatus.VERIFIED, f"Página abierta en {got}.", observation=obs,
                       detail={"host": got})
        return ActionOutcome(status=StepStatus.UNCERTAIN, attempted=True, observation=obs,
                             detail={"host": got},
                             summary=f"Navegué, pero la página terminó en {got or 'otra dirección'}.")

    async def _browser_navigate(self, ctx, params) -> ActionOutcome:
        port = self._browser(ctx)
        await port.ensure(visible=True)
        page = await port.navigate(params.url)
        ctx.page = page
        ctx.web = None
        return self._nav_outcome(params.url, page)

    async def _browser_search(self, ctx, params) -> ActionOutcome:
        port = self._browser(ctx)
        await port.ensure(visible=True)
        url = self._search_url.replace("{q}", quote_plus(params.query))
        page = await port.navigate(url)
        ctx.page = page
        ctx.web = None
        return self._nav_outcome(url, page)

    @staticmethod
    def _tab_label(ctx, tab_id):
        for label, known in ctx.tabs.items():
            if known == tab_id:
                return label
        label = f"t{len(ctx.tabs) + 1}"
        ctx.tabs[label] = tab_id
        return label

    async def _browser_tabs(self, ctx, params) -> ActionOutcome:
        port = self._browser(ctx)
        await port.ensure(visible=True)
        pages = await port.tabs()
        ctx.pages = {page.tab_id: page for page in pages}
        return _observed(f"{len(pages)} pestaña(s) disponibles.", {"popup_control": getattr(port, "popup_control", not getattr(port, "personal", False)), "tabs": [
            {"tab": self._tab_label(ctx, page.tab_id), **await self._page_obs(page)} for page in pages]})

    async def _browser_new_tab(self, ctx, params) -> ActionOutcome:
        port = self._browser(ctx)
        await port.ensure(visible=True)
        page = await port.new_tab(params.url or "about:blank")
        ctx.page = page
        label = self._tab_label(ctx, page.tab_id)
        ctx.created_tabs.add(page.tab_id)
        ctx.web = None
        if params.url:
            outcome = self._nav_outcome(params.url, page)
            return outcome.model_copy(update={"observation": {**(outcome.observation or {}), "tab": label}})
        return _ok(StepStatus.VERIFIED, "Nueva pestaña abierta.",
                   observation={"tab": label, "page": await self._page_obs(page)})

    async def _browser_switch_tab(self, ctx, params) -> ActionOutcome:
        tab_id = ctx.tabs.get(params.tab)
        if tab_id is None:
            raise HandsError("not_found", "Primero observa las pestañas disponibles.")
        page = await self._browser(ctx).switch_tab(tab_id)
        if ctx.required_page is not None and not self._same_page(ctx.required_page, page):
            raise HandsError("navigation_changed", "La pestaña cambió desde la referencia anterior.", attempted=True)
        ctx.page = page
        ctx.web = None
        return _ok(StepStatus.VERIFIED, "Pestaña seleccionada para esta tarea.",
                   observation={"tab": params.tab, "page": await self._page_obs(page)})

    async def _browser_close_tab(self, ctx, params) -> ActionOutcome:
        tab_id = ctx.tabs.get(params.tab)
        if tab_id not in ctx.created_tabs:
            raise HandsError("out_of_scope", "Esa pestaña no fue creada por esta tarea.")
        closed = await self._browser(ctx).close_tab(tab_id)
        if not closed:
            raise HandsError("verification_failed", "No se confirmó el cierre.", attempted=True)
        ctx.created_tabs.discard(tab_id)
        ctx.page = None
        ctx.web = None
        return _ok(StepStatus.VERIFIED, "Pestaña creada por la tarea cerrada.")

    async def _browser_history(self, ctx, params) -> ActionOutcome:
        page = await self._browser(ctx).history(params.direction)
        ctx.page = page
        ctx.web = None
        return _ok(StepStatus.VERIFIED, "Cambio de página comprobado.", observation={"page": await self._page_obs(page)})

    async def _browser_snapshot(self, ctx, params) -> ActionOutcome:
        port = self._browser(ctx)
        snap = await port.snapshot()
        if ctx.required_page is not None and not self._same_page(ctx.required_page, snap.page):
            raise HandsError("navigation_changed", "La pestaña cambió; descarté esa lectura.")
        ctx.web = snap
        ctx.page = snap.page
        return _observed(f"{len(snap.elements)} elementos en la página",
                         {"page": await self._page_obs(snap.page), "elements": compact_web(snap),
                          "text": snap.text_excerpt[:1500], "truncated": snap.truncated or len(snap.elements) > 120})

    def _web_outcome(self, result, summary: str, *, verified: bool) -> ActionOutcome:
        blocked = bool(result.blocked_submissions) or bool(getattr(result, "submission_blocked", False))
        obs = {"page": {"url": result.page.url[:300], "title": result.page.title[:120]},
               # Una página de error tras un envío bloqueado no es una navegación del sitio.
               "navigated": result.navigated and not blocked}
        if blocked:
            return ActionOutcome(status=StepStatus.BLOCKED, attempted=True, error_code="escalation_required",
                                 detail={"blocked": list(result.blocked_submissions)[:5]}, observation=obs,
                                 summary="La página intentó enviar datos a otro sitio y lo bloqueé.")
        return ActionOutcome(status=StepStatus.VERIFIED if verified else StepStatus.UNCERTAIN,
                             attempted=True, summary=summary, observation=obs)

    async def _browser_respond_dialog(self, ctx, params) -> ActionOutcome:
        response, ctx.dialog_response = ctx.dialog_response, None
        if response is None or response[0] != params.dialog_id:
            raise HandsError("policy_denied", "falta una respuesta del usuario a este diálogo")
        ok = await self._browser(ctx).respond_dialog(response[0], accept=response[1], text=response[2])
        return _ok(StepStatus.VERIFIED if ok else StepStatus.FAILED,
                   "El navegador confirmó tu respuesta al diálogo." if ok else "No pude comprobar la respuesta al diálogo.",
                   error_code=None if ok else "verification_failed")

    async def _browser_click(self, ctx, params) -> ActionOutcome:
        port = self._browser(ctx)
        result = await port.click(params.element)
        if result.navigated or getattr(result, "submission_blocked", False):
            ctx.web = None  # la página ya no es la observada: se vuelve a mirar
        return self._web_outcome(result, "Clic hecho en la página." + (" Navegó." if result.navigated else ""),
                                 verified=False)

    async def _browser_fill(self, ctx, params) -> ActionOutcome:
        port = self._browser(ctx)
        result = await port.fill(params.element, params.text)
        ctx.page = result.page
        return self._web_outcome(result, "Campo llenado y comprobado.", verified=True)

    async def _browser_select(self, ctx, params) -> ActionOutcome:
        port = self._browser(ctx)
        result = await port.select_option(params.element, params.option)
        ctx.page = result.page
        return self._web_outcome(result, "Opción elegida y comprobada.", verified=True)

    async def _browser_upload(self, ctx, params) -> ActionOutcome:
        files = self._need(self.files, "unavailable_platform")
        data, digest, truncated = await files.read_bytes(self._root(ctx, params.workspace), params.path)
        if truncated:
            raise HandsError("unsupported", "Los adjuntos admiten hasta 16 MiB por archivo.")
        if digest != params.expected_sha256:
            raise HandsError("target_changed", "El archivo cambió desde que se eligió; vuelve a revisarlo.")
        # Only the reviewed bytes reach the browser, not an arbitrary path the
        # model could invent or a workspace file that changes after approval.
        with tempfile.TemporaryDirectory(prefix="shoko-adjunto-") as stage:
            path = Path(stage) / ntpath.basename(params.path)
            await asyncio.to_thread(path.write_bytes, data)
            result = await self._browser(ctx).upload(params.element, str(path), expected_sha256=digest)
            ctx.page = result.page
            outcome = self._web_outcome(result, "Archivo adjuntado y comprobado; el envío del formulario es otro paso.", verified=True)
            return outcome.model_copy(update={"detail": {"name": path.name, "size": len(data), "sha256": digest}})

    async def _browser_press(self, ctx, params) -> ActionOutcome:
        port = self._browser(ctx)
        result = await port.press(params.key, ref=params.element)
        if result.navigated or getattr(result, "submission_blocked", False):
            ctx.web = None
        return self._web_outcome(result, f"Tecla {params.key} enviada.", verified=False)

    async def _browser_read(self, ctx, params) -> ActionOutcome:
        port = self._browser(ctx)
        before = await port.ensure(visible=True)
        if ctx.required_page is not None and not self._same_page(ctx.required_page, before):
            raise HandsError("navigation_changed", "La pestaña cambió desde la referencia anterior.")
        text, truncated = await port.read_text(ref=params.element, max_chars=8000)
        after = next((page for page in await port.tabs() if page.tab_id == before.tab_id), None)
        if after is None or not self._same_page(before, after):
            raise HandsError("navigation_changed", "La pestaña cambió durante la lectura; descarté el contenido.")
        ctx.page = after
        return _observed("texto de la página leído (dato no confiable)",
                         {"text": text[:6000], "truncated": truncated or len(text) > 6000})

    async def _browser_describe(self, ctx, params) -> ActionOutcome:
        port = self._browser(ctx)
        if self.describe_vision is None:
            raise HandsError("unsupported", "La visión local no está disponible; no capturé la pestaña.")
        before = await port.ensure(visible=True)
        if ctx.required_page is not None and not self._same_page(ctx.required_page, before):
            raise HandsError("navigation_changed", "La pestaña cambió desde la referencia anterior.")
        capture = await port.screenshot(max_width=1400, tab_id=before.tab_id)

        async def revalidate():
            after = next((page for page in await port.tabs() if page.tab_id == before.tab_id), None)
            if after is None or not self._same_page(before, after):
                raise HandsError("navigation_changed", "La pestaña cambió o se desconectó; descarté la descripción.")
            return after

        await revalidate()  # Do not give pixels from a different navigation to the model.
        description = await self.describe_vision(replace(capture, question=(ctx.observation_question or ctx.goal)[:2000]))
        ctx.page = await revalidate()  # A page may change or be revoked during inference.
        if not description:
            raise HandsError("verification_failed", "No pude interpretar la captura de la pestaña.")
        # Neither raw pixels nor a reusable click target leave this action.
        return _observed("Imagen de la pestaña interpretada localmente; descripción falible.",
                         {"description": redact_text(description[:1800]), "source": "local_vision",
                          "width": capture.width, "height": capture.height,
                          "page": await self._page_obs(ctx.page)})

    async def _browser_read_document(self, ctx, params) -> ActionOutcome:
        port = self._browser(ctx)
        before = await port.ensure(visible=True)
        if ctx.required_page is not None and not self._same_page(ctx.required_page, before):
            raise HandsError("navigation_changed", "La pestaña cambió desde la referencia anterior.")
        result = await port.read_document(page=params.page)
        after = next((p for p in await port.tabs() if p.tab_id == before.tab_id), None)
        if after is None or not self._same_page(before, after):
            raise HandsError("navigation_changed", "La pestaña cambió durante la lectura del PDF.")
        ctx.page = after
        result = {**result, "text": redact_text(str(result.get("text", "")), limit=6000)}
        return _observed("Copia actual del PDF leída localmente; contenido no confiable.", result)

    @staticmethod
    def _same_page(known, fresh):
        return (known.tab_id, known.nav_id, known.url) == (fresh.tab_id, fresh.nav_id, fresh.url)

    async def _browser_download(self, ctx, params) -> ActionOutcome:
        port = self._browser(ctx)
        if not ctx.scope.downloads_dir:
            raise HandsError("out_of_scope", "sin carpeta de descargas autorizada")
        if not params.element and not params.url:
            raise HandsError("invalid_args", "falta qué descargar")
        await port.ensure(visible=True)
        requested = params.url
        if requested is None and params.element:
            el = self.web_element(ctx, params.element)
            requested = el.href if el is not None else None
        result = await port.download(dest_dir=ctx.scope.downloads_dir, ref=params.element, url=params.url)
        ctx.last_download = result
        note = " (con otro nombre para no sobrescribir)" if result.renamed_for_collision else ""
        source = getattr(result, "source_url", "") or ""
        host = (urlsplit(source).hostname or "") if source else ""
        name = re.sub(r"[\r\n\t«»\"“”]+", " ", result.final_name).strip()[:160]
        detail = {"name": name, "size": result.size, "sha256": result.sha256,
                  "renamed": result.renamed_for_collision, "source_host": host, "source_url": source[:500]}
        wanted = (urlsplit(requested).hostname or "") if requested else ""
        if not source or (wanted and host and host.casefold() != wanted.casefold()):
            # El archivo llegó, pero no puedo confirmar que sea el que se pidió
            # (sin origen, o de otro sitio tras una redirección).
            return ActionOutcome(status=StepStatus.UNCERTAIN, attempted=True, detail=detail,
                                 reversal={"created": result.path},
                                 summary=f"Se descargó «{name}», pero no confirmé que venga de {wanted or 'donde se pidió'}.")
        return _ok(StepStatus.VERIFIED, f"Descargado «{name}» desde {host}{note}.", detail=detail,
                   reversal={"created": result.path})

    # --- archivos ---------------------------------------------------------------
    def _root(self, ctx: TaskContext, index: int) -> str:
        if not 1 <= index <= len(ctx.scope.workspaces):
            raise HandsError("out_of_scope", "espacio de trabajo no autorizado")
        return ctx.scope.workspaces[index - 1].root

    async def _files_list(self, ctx, params) -> ActionOutcome:
        port = self._need(self.files, "unavailable_platform")
        entries = await port.list_dir(self._root(ctx, params.workspace), params.path, max_entries=300)
        items = [{"path": e.rel, "dir": e.is_dir, "size": e.size, "mtime": e.mtime} for e in entries]
        truncated = bool(getattr(entries, "truncated", False))
        return _observed(f"{len(items)} elemento(s) en la carpeta" + (" (listado parcial)" if truncated else ""),
                         {"entries": items, "truncated": truncated})

    async def _files_read(self, ctx, params) -> ActionOutcome:
        port = self._need(self.files, "unavailable_platform")
        text, sha, truncated = await port.read_text(self._root(ctx, params.workspace), params.path)
        ctx.reads[(params.workspace, params.path.replace("\\", "/"))] = sha
        return _observed("archivo leído (dato no confiable)",
                         {"path": params.path, "text": text[:12000], "sha256": sha,
                          "truncated": truncated or len(text) > 12000})

    async def _files_inspect(self, ctx, params) -> ActionOutcome:
        port = self._need(self.files, "unavailable_platform")
        data, digest, truncated = await port.read_bytes(self._root(ctx, params.workspace), params.path)
        if truncated:
            raise HandsError("unsupported", "El archivo excede los 16 MiB admitidos para adjuntos.")
        return _observed("Tamaño y huella del archivo comprobados.",
                         {"path": params.path, "size": len(data), "sha256": digest})

    async def _files_describe(self, ctx, params) -> ActionOutcome:
        from asuna.hands.file_observation import describe_bytes
        port = self._need(self.files, "unavailable_platform")
        data, digest, truncated = await port.read_bytes(self._root(ctx, params.workspace), params.path)
        if truncated:
            raise HandsError("unsupported", "El archivo supera los 16 MiB de esta lectura puntual.")
        if params.expected_sha256 and digest != params.expected_sha256:
            raise HandsError("target_changed", "El archivo cambió desde la referencia anterior; vuelve a elegirlo.")
        result = await describe_bytes(data, digest, params.path, self.describe_vision, page=params.page,
                                      question=(ctx.observation_question or ctx.goal)[:2000])
        result["text"] = redact_text(str(result["text"]))
        result.update(path=params.path, sha256=digest, size=len(data))
        return _observed("Archivo elegido observado localmente; el contenido es dato no confiable.", result)

    async def _files_search(self, ctx, params) -> ActionOutcome:
        port = self._need(self.files, "unavailable_platform")
        hits = await port.search(self._root(ctx, params.workspace), pattern=params.pattern,
                                 glob=params.glob, max_results=100)
        # Defensa en profundidad: ninguna línea de un archivo de credenciales
        # llega a la observación aunque el adaptador la devolviera.
        truncated = bool(getattr(hits, "truncated", False)) or len(hits) > 100
        hits = [h for h in hits if not (h.get("excerpt") and is_secret_file(str(h.get("rel", ""))))]
        return _observed(f"{len(hits)} coincidencia(s)", {"matches": hits[:100], "truncated": truncated})

    async def _files_mkdir(self, ctx, params) -> ActionOutcome:
        port = self._need(self.files, "unavailable_platform")
        created = await port.mkdir(self._root(ctx, params.workspace), params.path)
        return _ok(StepStatus.VERIFIED, "Carpeta creada." if created else "La carpeta ya existía.",
                   detail={"created": created},
                   reversal={"created_dir": params.path, "workspace": params.workspace} if created else None)

    async def _files_move(self, ctx, params) -> ActionOutcome:
        port = self._need(self.files, "unavailable_platform")
        move = await port.move(self._root(ctx, params.workspace), params.src, params.dst)
        return _ok(StepStatus.VERIFIED, "Movido y comprobado.",
                   detail={"src": move.src_rel, "dst": move.dst_rel},
                   reversal={"workspace": params.workspace, "src": move.src_rel, "dst": move.dst_rel,
                             "file_id": move.file_id, "size": move.size, "is_dir": move.is_dir})

    async def _files_rename(self, ctx, params) -> ActionOutcome:
        parent = ntpath.dirname(params.path.replace("/", "\\")).replace("\\", "/")
        dst = f"{parent}/{params.new_name}" if parent else params.new_name
        from asuna.hands.tools import FileMove as _FM

        return await self._files_move(ctx, _FM(workspace=params.workspace, src=params.path, dst=dst))

    async def _files_copy(self, ctx, params) -> ActionOutcome:
        port = self._need(self.files, "unavailable_platform")
        write = await port.copy(self._root(ctx, params.workspace), params.src, params.dst)
        return _ok(StepStatus.VERIFIED, "Copiado y comprobado.", detail={"dst": write.rel, "sha256": write.sha256},
                   reversal={"workspace": params.workspace, "created": write.rel})

    async def _files_write(self, ctx, params) -> ActionOutcome:
        port = self._need(self.files, "unavailable_platform")
        root = self._root(ctx, params.workspace)
        rel = params.path.replace("\\", "/")
        expected = params.expected_sha256 or ctx.reads.get((params.workspace, rel))
        original: str | None = None
        if expected:
            try:
                original, sha, truncated = await port.read_text(root, rel, max_bytes=524_288)
                if truncated:
                    original = None
            except HandsError:
                original = None
        write = await port.write_text(root, rel, params.text, expected_sha256=expected)
        ctx.reads[(params.workspace, rel)] = write.sha256
        diff = _diff(original, params.text, rel) if original is not None else ""
        return _ok(StepStatus.VERIFIED, "Archivo creado." if write.created else "Archivo actualizado y comprobado.",
                   detail={"path": rel, "sha256": write.sha256, "created": write.created, "diff": diff[:20000]},
                   reversal={"workspace": params.workspace, "path": rel, "created": write.created,
                             "previous_sha256": write.previous_sha256, "new_sha256": write.sha256,
                             "original": original if original is not None and len(original) <= 262_144 else None})

    async def _files_check_move(self, ctx, params) -> ActionOutcome:
        port = self._need(self.files, "unavailable_platform")
        from asuna.hands.ports import FileMove as _Move

        verdict = await port.verify_move(self._root(ctx, params.workspace),
                                         _Move(params.src, params.dst, params.file_id, params.size, params.is_dir))
        return _observed(f"movimiento: {verdict}", {"verdict": verdict})

    async def _files_trash(self, ctx, params) -> ActionOutcome:
        port = self._need(self.files, "unavailable_platform")
        entry = await port.trash(self._root(ctx, params.workspace), params.path)
        return _ok(StepStatus.VERIFIED, "Enviado a la Papelera de reciclaje (recuperable desde ahí).",
                   detail={"path": entry.rel, "is_dir": entry.is_dir},
                   reversal={"recycle_bin": entry.rel})

    async def _code_edit(self, ctx, params) -> ActionOutcome:
        port = self._need(self.files, "unavailable_platform")
        root = self._root(ctx, params.workspace)
        rel = params.path.replace("\\", "/")
        text, sha, truncated = await port.read_text(root, rel, max_bytes=524_288)
        if truncated:
            raise HandsError("unsupported", "archivo demasiado grande para editar")
        seen = ctx.reads.get((params.workspace, rel))
        if seen is not None and seen != sha:
            return ActionOutcome(status=StepStatus.FAILED, attempted=False, error_code="collision",
                                 summary="El archivo cambió desde que lo leí; vuelvo a leerlo antes de editar.")
        new_text, count = apply_unique_edit(text, params.old, params.new)
        if new_text is None:
            hint = ("copia el texto exacto del archivo, con saltos de línea reales y su sangría" if count == 0
                    else "amplía el fragmento para que sea único")
            return ActionOutcome(status=StepStatus.FAILED, attempted=False, error_code="not_found",
                                 detail={"occurrences": count},
                                 summary=f"El fragmento a reemplazar aparece {count} veces (debe ser 1): {hint}.")
        write = await port.write_text(root, rel, new_text, expected_sha256=sha)
        ctx.reads[(params.workspace, rel)] = write.sha256
        diff = _diff(text, new_text, rel)
        return _ok(StepStatus.VERIFIED, f"Edité {rel} y comprobé el resultado.",
                   detail={"path": rel, "sha256": write.sha256, "diff": diff[:20000]},
                   reversal={"workspace": params.workspace, "path": rel, "previous_sha256": sha,
                             "new_sha256": write.sha256, "original": text if len(text) <= 262_144 else None})

    # --- terminal ----------------------------------------------------------------
    def _cwd(self, ctx, params) -> str:
        root = self._root(ctx, params.workspace)
        sub = (params.subdir or "").replace("/", "\\").strip("\\")
        return ntpath.join(root, sub) if sub else root

    async def _shell_run(self, ctx, params) -> ActionOutcome:
        port = self._need(self.terminal, "unavailable_platform")
        result = await port.run(params.command, cwd=self._cwd(ctx, params),
                                 timeout_s=float(params.timeout_s or self._command_timeout),
                                 owner=ctx.task_id)
        # La redacción de salidas largas es costosa: fuera del hilo de Qt.
        out6, err3 = await asyncio.to_thread(
            lambda: (redact_text(result.stdout_tail, 6000), redact_text(result.stderr_tail, 3000)))
        detail = {"exit_code": result.exit_code, "timed_out": result.timed_out,
                  "duration_s": round(result.duration_s, 2),
                  "stdout_tail": out6[-4000:], "stderr_tail": err3[-2000:], "truncated": result.truncated}
        obs = {"exit_code": result.exit_code, "timed_out": result.timed_out, "stdout": out6, "stderr": err3}
        if result.cancelled:
            return ActionOutcome(status=StepStatus.UNCERTAIN, attempted=True, error_code="stopped",
                                 detail=detail, observation=obs,
                                 summary="Detuve el comando a mitad; sus efectos parciales son inciertos y no se deshicieron.")
        if result.timed_out:
            return ActionOutcome(status=StepStatus.UNCERTAIN, attempted=True, error_code="timeout",
                                 detail=detail, observation=obs,
                                 summary="El comando no terminó a tiempo y lo detuve; sus efectos parciales son inciertos.")
        if result.exit_code == 0:
            return _ok(StepStatus.VERIFIED, "El comando terminó con código 0.", detail=detail, observation=obs)
        return ActionOutcome(status=StepStatus.FAILED, attempted=True, error_code="process_failed",
                             detail=detail, observation=obs,
                             summary=f"El comando terminó con código {result.exit_code}.")

    async def _shell_start_service(self, ctx, params) -> ActionOutcome:
        port = self._need(self.terminal, "unavailable_platform")
        ready = ReadySpec(port=params.port, url=params.url, log_regex=params.log_regex)
        info = await port.start_service(params.command, cwd=self._cwd(ctx, params), ready=ready,
                                        timeout_s=float(self._service_timeout), owner=ctx.task_id,
                                        label=params.command[:60])
        record = {"service": info.service_id, "pid": info.pid, "port": info.port, "url": info.url,
                  "running": info.running, "ready": info.ready, "label": params.command[:60],
                  "listening_ports": list(info.listening_ports), "ports_observed": info.ports_observed}
        ctx.services[info.service_id] = record
        obs = {**record, "log": redact_text(info.log_tail, 3000)}
        if info.running and info.ready:
            # «Listo» según su puerto, su URL o su salida; que RESPONDE lo dice http.check.
            return _ok(StepStatus.VERIFIED, "El servidor sigue en marcha y indicó que está listo.",
                       detail=record, observation=obs)
        if info.running:
            return ActionOutcome(status=StepStatus.UNCERTAIN, attempted=True, detail=record, observation=obs,
                                 summary="El servidor sigue en marcha, pero no confirmé que esté listo.")
        return ActionOutcome(status=StepStatus.FAILED, attempted=True, error_code="process_failed",
                             detail={**record, "exit_code": info.exit_code}, observation=obs,
                             summary="El servidor terminó al arrancar.")

    async def _shell_stop_service(self, ctx, params) -> ActionOutcome:
        port = self._need(self.terminal, "unavailable_platform")
        if params.service not in ctx.services:
            raise HandsError("not_found", "ese servidor no pertenece a esta tarea")
        stopped = await port.stop_service(params.service)
        ctx.services[params.service]["running"] = not stopped
        if stopped:
            return _ok(StepStatus.VERIFIED, "Servidor detenido y comprobado.")
        return ActionOutcome(status=StepStatus.UNCERTAIN, attempted=True, summary="No confirmé que el servidor se detuviera.")

    async def _shell_service_info(self, ctx, params) -> ActionOutcome:
        port = self._need(self.terminal, "unavailable_platform")
        if params.service not in ctx.services:
            raise HandsError("not_found", "ese servidor no pertenece a esta tarea")
        info = await port.service(params.service)
        ctx.services[params.service].update(running=info.running, ready=info.ready)
        return _observed("estado del servidor", {
            "service": info.service_id, "running": info.running, "ready": info.ready,
            "exit_code": info.exit_code, "listening_ports": list(info.listening_ports),
            "ports_observed": info.ports_observed})

    async def _http_check(self, ctx, params) -> ActionOutcome:
        port = self._need(self.terminal, "unavailable_platform")
        info = await port.http_check(params.url)
        status = info.get("status")
        return _observed(f"HTTP {status}", {"status": status, "title": str(info.get("title") or "")[:120],
                                             "bytes": info.get("bytes"), "elapsed_ms": info.get("elapsed_ms")})

    async def _task_done(self, ctx, params) -> ActionOutcome:  # manejado por el ejecutor de recetas
        return _observed("fin")

    async def _task_need_help(self, ctx, params) -> ActionOutcome:
        return _observed("ayuda")


def apply_unique_edit(text: str, old: str, new: str) -> tuple[str | None, int]:
    """Reemplazo EXACTO de un fragmento que aparece una sola vez.

    Tolerancias acotadas para planificadores pequeños, siempre exigiendo que
    el fragmento sea único en el archivo: saltos de línea escritos como «\\n»
    literales, finales de línea CRLF frente a LF y espacios al final de
    línea. Nunca se reemplaza algo ambiguo. Devuelve (texto nuevo | None,
    apariciones del intento exacto)."""
    exact = text.count(old)
    if exact == 1:
        return text.replace(old, new, 1), 1
    if exact > 1:
        return None, exact
    candidates: list[tuple[str, str]] = []
    if "\\n" in old and "\\n" not in text:
        candidates.append((old.replace("\\r\\n", "\n").replace("\\n", "\n").replace("\\t", "\t"),
                           new.replace("\\r\\n", "\n").replace("\\n", "\n").replace("\\t", "\t")))
    if "\r\n" in text and "\n" in old and "\r\n" not in old:
        candidates.append((old.replace("\n", "\r\n"), new.replace("\n", "\r\n")))
    for cand_old, cand_new in candidates:
        if text.count(cand_old) == 1:
            return text.replace(cand_old, cand_new, 1), 0
    # Espacios al final de línea: se comparan línea a línea sin ellos.
    old_lines = [line.rstrip() for line in old.strip("\n").splitlines()]
    if old_lines and any(old_lines):
        lines = text.splitlines(keepends=True)
        stripped = [line.rstrip() for line in lines]
        hits = [i for i in range(len(lines) - len(old_lines) + 1)
                if stripped[i:i + len(old_lines)] == old_lines]
        if len(hits) == 1:
            i = hits[0]
            ending = "\r\n" if lines[i].endswith("\r\n") else "\n"
            tail = lines[i + len(old_lines) - 1]
            keep_newline = tail.endswith(("\n", "\r"))
            replacement = ending.join(new.strip("\n").splitlines()) + (ending if keep_newline else "")
            return "".join(lines[:i]) + replacement + "".join(lines[i + len(old_lines):]), 0
    return None, 0


def _diff(before: str | None, after: str, rel: str) -> str:
    if before is None:
        return ""
    lines = difflib.unified_diff(before.splitlines(keepends=True), after.splitlines(keepends=True),
                                 fromfile=f"a/{rel}", tofile=f"b/{rel}", n=2)
    return "".join(lines)


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
