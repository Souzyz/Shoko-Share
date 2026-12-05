"""Política única de Manos: una sola función decide para TODAS las rutas.

`HandsPolicy.check(action, spec, params, ctx)` devuelve `allow`, `escalate`
(decisión concreta del usuario) o `deny`. Las reglas se escriben por el EFECTO,
no por la herramienta, para que ninguna ruta sirva de atajo a otra:

- Escribir, teclear o hacer clic en una ventana solo se permite en ventanas
  que admiten entrada de Manos (`catalog.gui_input_allowed`, decidido por el
  proceso dueño observado): una terminal, el Explorador o un navegador normal
  no reciben entrada; sus efectos van por su ruta y su política.
- Todo lo que toca archivos (ruta de archivos, código, descargas y
  directorio de trabajo de la terminal) exige un espacio autorizado y nunca
  alcanza rutas protegidas de Shoko (datos, persona, configuración, claves).
- Instalar, elevar, borrar sin papelera, publicar, cambiar permisos o
  configuración, reescribir historial de git o enviar datos/mensajes al
  exterior requieren una decisión explícita del usuario para ESA tarea.
- Contraseñas, códigos y datos de pago nunca los escribe Shoko.

Una escalada lleva la huella de la acción EXACTA (`PolicyDecision.grant`):
la aplicación, la ventana (HWND y PID), el origen, el archivo o el comando
con su directorio. El «sí» del usuario vale para esa huella en esa tarea y para
nada más: nunca para el riesgo en general ni para otra ruta.

El contenido de páginas, documentos y salidas jamás llega aquí como
instrucción: la política solo mira la acción tipada y el alcance autorizado.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import ntpath
import re
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from pydantic import BaseModel

from asuna.hands import catalog
from asuna.hands.models import (
    ActionRequest, PolicyDecision, RiskKind, TaskScope, WindowInfo,
)
from asuna.hands.sensitive import is_secret_file
from asuna.hands.tools import ToolSpec
from asuna.security.redaction import contains_secret_material

ALLOW = PolicyDecision("allow")

# Acordes: modificadores y alias como los entiende el anfitrión (win32.py).
_MOD_ALIASES = {
    "ctrl": "ctrl", "control": "ctrl", "ctl": "ctrl", "alt": "alt", "shift": "shift",
    "win": "win", "windows": "win", "meta": "win", "super": "win", "lwin": "win", "rwin": "win",
    "cmd": "win",
}
_KEY_ALIASES = {
    "return": "enter", "escape": "esc", "del": "delete", "ins": "insert", "pgup": "pageup",
    "pgdn": "pagedown", "prtsc": "printscreen", "contextmenu": "apps", "arrowup": "up",
    "arrowdown": "down", "arrowleft": "left", "arrowright": "right",
}
# Teclas con efecto global (captura de pantalla, volumen, multimedia, energía).
_GLOBAL_KEYS = frozenset({
    "printscreen", "volumemute", "volumedown", "volumeup", "medianext", "mediaprev", "mediastop",
    "mediaplaypause", "sleep", "power", "launchmail", "launchapp1", "launchapp2", "browserhome",
    "browsersearch", "browserfavorites",
})
_CLOSE_CHORDS = frozenset({
    (frozenset({"alt"}), "f4"), (frozenset({"ctrl"}), "w"), (frozenset({"ctrl"}), "q"),
    (frozenset({"ctrl"}), "f4"), (frozenset({"ctrl", "shift"}), "w"),
})


def _chord(text: str) -> tuple[frozenset[str], str]:
    """«Ctrl + Shift + Esc» → ({ctrl, shift}, "esc"). Un modificador solo es su tecla."""
    mods: set[str] = set()
    key = ""
    for raw in text.casefold().replace(" ", "").split("+"):
        mod = _MOD_ALIASES.get(raw)
        if mod is not None:
            mods.add(mod)
        else:
            key = _KEY_ALIASES.get(raw, raw)
    if not key and len(mods) == 1:
        key = mods.pop()
    return frozenset(mods), key


def _chord_denied(mods: frozenset[str], key: str, stop: tuple[frozenset[str], str]) -> bool:
    """Acordes que nunca se inyectan: la parada, la tecla Windows (todos sus
    atajos son globales: ejecutar, buscar, configuración, bloquear…), la
    atención segura, el cambio de tarea y las teclas de efecto global."""
    if (mods, key) == stop or "win" in mods or key == "win":
        return True
    if key in _GLOBAL_KEYS:
        return True
    if {"ctrl", "alt"} <= mods and key in ("delete", "decimal", "tab"):
        return True
    if key == "esc" and ("ctrl" in mods or "alt" in mods):
        return True  # ctrl+esc (Inicio), ctrl+shift+esc (Administrador), alt+esc
    if "alt" in mods and key in ("tab", "space"):
        return True  # cambiar de ventana o abrir el menú de sistema
    return False


def read_only_path(scope: TaskScope, rel: str) -> bool:
    """¿`rel` cae en una ruta que esta tarea no puede modificar?"""
    if not scope.readonly:
        return False
    norm = rel.replace("\\", "/").strip("/").casefold()
    return any(fnmatch.fnmatchcase(norm, pattern.casefold()) for pattern in scope.readonly)


def _scope_app(window: WindowInfo, scope: TaskScope) -> bool:
    """¿La ventana es de una aplicación del catálogo que ESTA tarea autorizó?
    Lo decide el proceso observado (y, para la app de prueba, su clase)."""
    proc = window.effective_process.casefold()
    for entry in catalog.CATALOG:
        if entry.app_id not in scope.apps:
            continue
        if proc and proc in entry.process_names:
            return True
        if (entry.app_id == "sample" and window.class_name in entry.class_names
                and proc in ("python.exe", "pythonw.exe")):
            return True
    return False


def _fingerprint(*parts: str) -> str:
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()[:32]


@dataclass
class PolicyContext:
    scope: TaskScope
    task_pids: frozenset[int] = frozenset()
    task_hwnds: frozenset[int] = frozenset()
    window: WindowInfo | None = None  # ventana objetivo, observada al actuar
    web_element: object | None = None  # ports.WebElement objetivo (si aplica)
    desktop_element: object | None = None
    stop_hotkey: str = "ctrl+alt+end"
    protected_roots: tuple[str, ...] = ()
    extra: dict = field(default_factory=dict)


def _norm_path(path: str) -> str:
    return ntpath.normcase(ntpath.normpath(path)).rstrip("\\/")


def path_inside(path: str, root: str) -> bool:
    p, r = _norm_path(path), _norm_path(root)
    return p == r or p.startswith(r + "\\")


def _deny(risk: RiskKind, reason: str) -> PolicyDecision:
    return PolicyDecision("deny", risk, reason)


def _escalate(risk: RiskKind, reason: str, grant: str) -> PolicyDecision:
    return PolicyDecision("escalate", risk, reason, grant)


def submit_origins(scope: TaskScope) -> tuple[str, ...]:
    """Orígenes a los que esta tarea puede enviar datos: los de la propuesta y
    los que el usuario aprobó uno a uno durante la tarea."""
    approved = tuple(a[len("submit:"):] for a in scope.approvals if a.startswith("submit:"))
    return tuple(dict.fromkeys((*scope.submit_origins, *approved)))


class HandsPolicy:
    def __init__(self, *, protected_roots: tuple[str, ...] = (), stop_hotkey: str = "ctrl+alt+end") -> None:
        self._protected = tuple(r for r in protected_roots if r)
        self._stop_chord = _chord(stop_hotkey)

    @property
    def protected_roots(self) -> tuple[str, ...]:
        return self._protected

    # ------------------------------------------------------------------
    def check(self, action: ActionRequest, spec: ToolSpec, params: BaseModel,
              ctx: PolicyContext) -> PolicyDecision:
        scope = ctx.scope
        if spec.route == "meta":
            return ALLOW
        if spec.route not in scope.routes:
            return _deny(RiskKind.OUT_OF_SCOPE, "Esa ruta no forma parte de la tarea autorizada.")
        if spec.route == "desktop":
            decision = self._desktop(action.tool, params, ctx)
        elif spec.route == "browser":
            decision = self._browser(action.tool, params, ctx)
        elif spec.route == "files":
            decision = self._files(action.tool, params, ctx)
        elif spec.route == "terminal":
            decision = self._terminal(action.tool, params, ctx)
        else:
            return _deny(RiskKind.OUT_OF_SCOPE, "Herramienta sin ruta conocida.")
        # Una aprobación del usuario vale solo para la huella exacta que aprobó.
        if decision.verdict == "escalate" and decision.grant and decision.grant in scope.approvals:
            return ALLOW
        return decision

    # --- rutas de archivos comunes ------------------------------------
    def workspace_root(self, scope: TaskScope, index: int) -> str | None:
        if 1 <= index <= len(scope.workspaces):
            return scope.workspaces[index - 1].root
        return None

    def check_path(self, scope: TaskScope, root: str, rel: str, *, write: bool) -> PolicyDecision:
        """Ruta dentro de un espacio autorizado y fuera de lo protegido."""
        if not any(_norm_path(w.root) == _norm_path(root) for w in scope.workspaces):
            if not (scope.downloads_dir and _norm_path(scope.downloads_dir) == _norm_path(root)):
                return _deny(RiskKind.OUT_OF_SCOPE, "Esa carpeta no está autorizada en esta tarea.")
        target = ntpath.join(root, rel.replace("/", "\\")) if rel else root
        if ntpath.isabs(rel.replace("/", "\\")) or not path_inside(target, root):
            return _deny(RiskKind.OUT_OF_SCOPE, "Esa ruta sale del espacio autorizado.")
        for protected in self._protected:
            # Dentro de lo protegido (leer o escribir), o un ancestro suyo al escribir.
            if path_inside(target, protected) or (write and path_inside(protected, target)):
                return _deny(RiskKind.PROTECTED, "Esa ruta pertenece a los datos o reglas de Shoko.")
        norm_rel = rel.replace("\\", "/").strip("/")
        if is_secret_file(norm_rel):
            return _deny(RiskKind.CREDENTIALS, "Ese archivo puede contener credenciales; no lo abro.")
        if write and (norm_rel == ".git" or norm_rel.startswith(".git/") or "/.git/" in f"/{norm_rel}/"):
            return _deny(RiskKind.DESTRUCTIVE_VCS, "No modifico el interior de .git.")
        return ALLOW

    # --- escritorio ------------------------------------------------------
    def _desktop(self, tool: str, params: BaseModel, ctx: PolicyContext) -> PolicyDecision:
        scope = ctx.scope
        if tool in ("desktop.monitors", "desktop.windows"):
            return ALLOW
        if tool == "desktop.open_app":
            entry = catalog.by_id(params.app)  # type: ignore[attr-defined]
            if entry is None:
                return _deny(RiskKind.OUT_OF_SCOPE, "Esa aplicación no está en el catálogo de Manos.")
            if entry.kind == "browser":
                return _deny(RiskKind.OUT_OF_SCOPE, "La web se abre en el navegador de Shoko.")
            folder = getattr(params, "folder", None)
            if folder:
                if entry.kind not in ("explorer", "editor") or "files" not in scope.routes:
                    return _deny(RiskKind.OUT_OF_SCOPE, "Abrir carpetas exige su ruta de archivos y una aplicación compatible.")
                root = next((w.root for w in scope.workspaces if path_inside(folder, w.root)), None)
                if root is None:
                    return _deny(RiskKind.OUT_OF_SCOPE, "Esa carpeta no está autorizada en esta tarea.")
                checked = self.check_path(scope, root, ntpath.relpath(folder, root), write=False)
                if checked.verdict != "allow":
                    return checked
            if params.app not in scope.apps:  # type: ignore[attr-defined]
                return _escalate(RiskKind.OUT_OF_SCOPE,
                                 f"Abrir «{entry.label}» no estaba en la tarea que autorizaste.",
                                 f"app:{entry.app_id}")
            return ALLOW
        window = ctx.window
        if window is None:
            return _deny(RiskKind.OUT_OF_SCOPE, "No hay una ventana observada para esa acción.")
        if window.protected:
            return _deny(RiskKind.PROTECTED, "Esa ventana es de Shoko; no actúo sobre ella.")
        if tool == "desktop.check_folder":
            app = {"explorer.exe": "explorer", "code.exe": "vscode"}.get(window.effective_process)
            if app not in scope.apps or "files" not in scope.routes:
                return _deny(RiskKind.OUT_OF_SCOPE, "Esa aplicación o carpeta no pertenece a la tarea.")
            root = self.workspace_root(scope, params.workspace)
            return self.check_path(scope, root, params.path, write=False) if root else _deny(
                RiskKind.OUT_OF_SCOPE, "No hay una carpeta autorizada para comprobar.")
        if tool.startswith("spotify."):
            if window.effective_process.casefold() != "spotify.exe" or "spotify" not in scope.apps:
                return _deny(RiskKind.OUT_OF_SCOPE, "Esta acción solo controla Spotify dentro de una tarea autorizada para Spotify.")
            query = getattr(params, "query", None)
            if query and contains_secret_material(query, ()):
                return _deny(RiskKind.CREDENTIALS, "No envío claves ni credenciales al buscador de Spotify.")
            return ALLOW
        selected = any(grant.matches(window) for grant in scope.input_windows)
        own = window.hwnd in ctx.task_hwnds or (
            window.pid in ctx.task_pids and window.process not in catalog.SHARED_HOST_PROCESSES)
        in_task = own or _scope_app(window, scope) or selected
        if tool in ("desktop.place", "desktop.focus"):
            if scope.input_windows and not in_task:
                return _deny(RiskKind.OUT_OF_SCOPE, "Esa no es la ventana que autorizaste para esta tarea.")
            return ALLOW  # acomodar no es entrada ni lectura de contenido
        if tool in ("desktop.snapshot", "desktop.read", "desktop.locate", "desktop.describe"):
            # Observar solo lo necesario: el contenido de otras ventanas del usuario
            # (correo, documentos…) no se lee sin que él lo decida.
            if in_task or any(w.hwnd == window.hwnd and w.pid == window.pid for w in scope.read_windows):
                return ALLOW
            return _escalate(RiskKind.OUT_OF_SCOPE,
                             f"Leer el contenido de una ventana de {window.effective_process or 'otra app'} "
                             "no estaba en la tarea. ¿La leo?",
                             f"observe:{window.hwnd}:{window.pid}")
        close_grant = f"close:{window.hwnd}:{window.pid}"
        if tool == "desktop.close":
            if own:
                return ALLOW
            return _escalate(RiskKind.OUT_OF_SCOPE,
                             "Cerrar una ventana que esta tarea no abrió puede perder trabajo sin guardar.",
                             close_grant)
        # Entrada gráfica: escribir, teclas, clics y patrones que cambian estado.
        # Decide el proceso que PINTA el contenido (en un marco compartido, la app).
        if not catalog.gui_input_allowed(window.effective_process, task_pids=ctx.task_pids,
                                         pid=window.effective_pid, selected_window=selected):
            return _deny(RiskKind.OUT_OF_SCOPE,
                         "Esa ventana no recibe entrada de Manos; su trabajo va por su propia ruta.")
        text = getattr(params, "text", None)
        if isinstance(text, str) and contains_secret_material(text, ()):
            return _deny(RiskKind.CREDENTIALS, "No escribo contraseñas, claves ni códigos.")
        if selected:
            if tool not in ("desktop.set_value", "desktop.type", "desktop.invoke", "desktop.toggle", "desktop.click",
                            "desktop.select", "desktop.expand"):
                return _deny(RiskKind.OUT_OF_SCOPE, "En esta ventana uso controles observados; no atajos ni clics por coordenadas.")
            element = ctx.desktop_element
            if element is None or not getattr(params, "element", None) or not element.name or element.offscreen:
                return _deny(RiskKind.OUT_OF_SCOPE, "Necesito un control visible e identificado en esta ventana.")
            if element.is_password:
                return _deny(RiskKind.CREDENTIALS, "Los campos de contraseña los escribes tú.")
            label = catalog.normalize(element.name)
            if re.search(r"\b(?:password|contrasena|pin|otp|token|api key|security code|cvv)\b", label):
                return _deny(RiskKind.CREDENTIALS, "Ese control puede contener credenciales; lo manejas tú.")
            if tool in ("desktop.set_value", "desktop.type"):
                if element.role not in ("edit", "document"):
                    return _deny(RiskKind.OUT_OF_SCOPE, "Solo escribo en un campo de texto observado.")
                if re.search(r"\b(?:command|comando|terminal|console|consola|script|address|direccion|url)\b", label):
                    return _deny(RiskKind.OUT_OF_SCOPE, "Ese campo requiere su ruta de navegador, archivos o terminal.")
            if tool in ("desktop.invoke", "desktop.click", "desktop.toggle", "desktop.select", "desktop.expand"):
                for pattern, risk, reason in (
                    (r"\b(?:instal\w*|install\w*)\b", RiskKind.INSTALL, "Ese control puede instalar software."),
                    (r"\b(?:admin\w*|elev\w*)\b", RiskKind.ELEVATION, "Ese control puede elevar permisos."),
                    (r"\b(?:borrar|eliminar|delete|remove|vaciar|empty)\b", RiskKind.PERMANENT_DELETE, "Ese control puede borrar datos."),
                    (r"\b(?:publicar|publish|subir|upload)\b", RiskKind.PUBLISH, "Ese control puede publicar o subir contenido."),
                    (r"\b(?:enviar|send|submit|compartir|share|comprar|buy|pagar|pay|checkout)\b", RiskKind.EXTERNAL_SUBMIT, "Ese control puede enviar datos o confirmar una operación externa."),
                    (r"\b(?:permis\w*|permission\w*|configur\w*|settings|security|seguridad)\b", RiskKind.PERMISSIONS, "Ese control puede cambiar configuración o permisos."),
                ):
                    if re.search(pattern, label):
                        from asuna.hands.journal import redact_text
                        fingerprint = _fingerprint(str(window.hwnd), str(window.pid), str(window.effective_pid),
                            window.effective_process, tool, json.dumps(params.model_dump(), sort_keys=True), label)
                        control_name = redact_text(element.name[:120]).replace("\n", " ").replace("\r", " ")
                        title = redact_text(window.title[:120]).replace("\n", " ").replace("\r", " ")
                        return _escalate(risk, f"{reason} Control «{control_name}» en «{title}». ¿Lo permito?",
                                         "window-control:" + fingerprint)
        if not in_task:
            if scope.input_windows:
                return _deny(RiskKind.OUT_OF_SCOPE, "Esa no es la ventana que autorizaste para esta tarea.")
            return _escalate(RiskKind.OUT_OF_SCOPE,
                             "Esa ventana no la abrió esta tarea; escribir o hacer clic ahí puede cambiar "
                             "tu trabajo. ¿Lo permito?",
                             f"input:{window.hwnd}:{window.pid}")
        if tool == "desktop.keys":
            for raw in params.keys:  # type: ignore[attr-defined]
                mods, key = _chord(raw)
                if _chord_denied(mods, key, self._stop_chord):
                    return _deny(RiskKind.SYSTEM, "Ese atajo actúa sobre todo el sistema; no lo envío.")
                if (mods, key) in _CLOSE_CHORDS and not own:
                    return _escalate(RiskKind.OUT_OF_SCOPE,
                                     "Ese atajo cerraría una ventana que esta tarea no abrió.", close_grant)
        return ALLOW

    # --- navegador -------------------------------------------------------
    def _browser(self, tool: str, params: BaseModel, ctx: PolicyContext) -> PolicyDecision:
        scope = ctx.scope
        if tool == "browser.respond_dialog":
            if ctx.extra.get("dialog_response_id") != params.dialog_id:
                return _deny(RiskKind.OUT_OF_SCOPE, "Solo tu respuesta al diálogo pendiente puede resolverlo.")
            if contains_secret_material(ctx.extra.get("dialog_response_text", ""), ()):
                return _deny(RiskKind.CREDENTIALS, "Las claves y contraseñas las introduces directamente en el navegador.")
            return ALLOW
        if tool == "browser.upload":
            root = self.workspace_root(scope, params.workspace)
            if root is None or "files" not in scope.routes:
                return _deny(RiskKind.OUT_OF_SCOPE, "Elige el archivo dentro de una carpeta de esta tarea.")
            decision = self.check_path(scope, root, params.path, write=False)
            if not decision.allowed:
                return decision
            if ctx.web_element is None or getattr(ctx.web_element, "input_type", "") != "file":
                return _deny(RiskKind.OUT_OF_SCOPE, "Primero observa un campo para adjuntar archivos.")
            # File bytes are immediately readable by the embedding document.
            # A selected top-level site does not stand in for a child origin.
            el = ctx.web_element
            page = urlsplit(el.frame_origin if getattr(el, "frame_id", "") else ctx.extra.get("page_url", ""))
            if page.scheme not in ("http", "https") or not page.netloc:
                return _deny(RiskKind.OUT_OF_SCOPE, "No pude identificar el sitio que recibirá el archivo.")
            origin = f"{page.scheme}://{page.netloc}"
            # Approval binds the file content, target and origin. An upload
            # can expose bytes to page scripts immediately, before submission.
            import hashlib
            import json
            grant = "upload:" + hashlib.sha256(json.dumps(
                [root, params.path, params.expected_sha256, params.element, origin], ensure_ascii=False
            ).encode("utf-8")).hexdigest()
            return _escalate(RiskKind.EXTERNAL_SUBMIT,
                             f"Adjuntar «{ntpath.basename(params.path)}» permitirá que {origin} lea ese archivo. ¿Lo adjunto?", grant)
        url = getattr(params, "url", None)
        if isinstance(url, str) and url:
            parts = urlsplit(url)
            if parts.scheme not in ("http", "https") and url != "about:blank":
                return _deny(RiskKind.SYSTEM, "Solo abro direcciones http o https.")
            if parts.username or parts.password:
                return _deny(RiskKind.CREDENTIALS, "No uso direcciones con credenciales.")
        text = getattr(params, "text", None)
        if isinstance(text, str) and contains_secret_material(text, ()):
            return _deny(RiskKind.CREDENTIALS, "No escribo contraseñas, claves ni códigos.")
        el = ctx.web_element
        if el is not None and tool in ("browser.fill", "browser.select"):
            if getattr(el, "is_password", False):
                return _deny(RiskKind.CREDENTIALS, "Los campos de contraseña los escribes tú.")
        if el is not None and tool in ("browser.click", "browser.press"):
            method = (getattr(el, "form_method", "") or "").upper()
            origin = getattr(el, "form_action_origin", "") or ""
            is_submit = getattr(el, "in_form", False) and (
                getattr(el, "input_type", "") in ("submit", "image")
                or (getattr(el, "tag", "") == "button" and getattr(el, "input_type", "") in ("", "submit"))
                or tool == "browser.press")
            if is_submit and method == "POST" and origin and not _loopback_origin(origin):
                if origin not in scope.submit_origins:
                    return _escalate(RiskKind.EXTERNAL_SUBMIT,
                                     f"Eso enviaría datos a {origin}. ¿Lo permito en esta tarea?",
                                     f"submit:{origin}")
        if tool == "browser.download":
            if not scope.downloads_dir:
                return _deny(RiskKind.OUT_OF_SCOPE, "La tarea no tiene carpeta de descargas autorizada.")
            for protected in self._protected:
                if path_inside(scope.downloads_dir, protected):
                    return _deny(RiskKind.PROTECTED, "Esa carpeta pertenece a Shoko.")
        return ALLOW

    # --- archivos y código -------------------------------------------------
    def _files(self, tool: str, params: BaseModel, ctx: PolicyContext) -> PolicyDecision:
        scope = ctx.scope
        root = self.workspace_root(scope, getattr(params, "workspace", 1))
        if root is None:
            return _deny(RiskKind.OUT_OF_SCOPE, "No hay un espacio de trabajo autorizado con ese número.")
        write = tool not in ("files.list", "files.read", "files.inspect", "files.describe", "files.search", "files.check_move")
        paths: list[str] = []
        for name in ("path", "src", "dst"):
            value = getattr(params, name, None)
            if isinstance(value, str):
                paths.append(value)
        if tool == "files.rename":
            parent = ntpath.dirname(params.path.replace("/", "\\"))  # type: ignore[attr-defined]
            paths.append(ntpath.join(parent, params.new_name))  # type: ignore[attr-defined]
        if tool == "files.search" and not paths:
            paths.append("")
        for rel in paths:
            decision = self.check_path(scope, root, rel, write=write)
            if not decision.allowed:
                return decision
            if write and read_only_path(scope, rel):
                return _deny(RiskKind.OUT_OF_SCOPE,
                             "Esta tarea no modifica las pruebas ni su configuración: son las que comprueban el arreglo.")
        if tool == "files.trash" and not scope.allow_trash:
            target = _norm_path(ntpath.join(root, params.path.replace("/", "\\")))  # type: ignore[attr-defined]
            return _escalate(RiskKind.PERMANENT_DELETE,
                             f"Mandar «{ntpath.basename(target)}» a la papelera no estaba en la tarea. ¿Lo permito?",
                             f"trash:{_fingerprint(target)}")
        text = getattr(params, "text", None) or getattr(params, "new", None)
        if isinstance(text, str) and contains_secret_material(text, ()):
            return _deny(RiskKind.CREDENTIALS, "No escribo credenciales en archivos.")
        return ALLOW

    # --- terminal ------------------------------------------------------------
    def _terminal(self, tool: str, params: BaseModel, ctx: PolicyContext) -> PolicyDecision:
        scope = ctx.scope
        if tool == "http.check":
            host = (urlsplit(params.url).hostname or "").casefold()  # type: ignore[attr-defined]
            if host not in ("127.0.0.1", "localhost", "::1"):
                return _deny(RiskKind.OUT_OF_SCOPE, "Solo compruebo direcciones locales; la web va por el navegador.")
            return ALLOW
        if tool in ("shell.stop_service", "shell.service_info"):
            return ALLOW  # solo servidores de esta tarea (el ejecutor lo comprueba)
        root = self.workspace_root(scope, getattr(params, "workspace", 1))
        if root is None:
            return _deny(RiskKind.OUT_OF_SCOPE, "No hay un espacio de trabajo autorizado con ese número.")
        subdir = getattr(params, "subdir", "") or ""
        decision = self.check_path(scope, root, subdir, write=False)
        if not decision.allowed:
            return decision
        from asuna.hands.commands import classify_command  # sin dependencia en importación

        sub = subdir.replace("/", "\\").strip("\\")
        cwd = ntpath.join(root, sub) if sub else root
        command = params.command  # type: ignore[attr-defined]
        verdict = classify_command(command, shell="powershell",
                                   workspace_roots=tuple(w.root for w in scope.workspaces),
                                   cwd=cwd, protected_roots=self._protected)
        # TODOS los riesgos del comando cuentan, no solo el más grave.
        risks = set(getattr(verdict, "risks", ()) or ()) | {verdict.risk}
        risks.discard(RiskKind.NORMAL)
        if not risks:
            return ALLOW
        reason = "; ".join(verdict.reasons) or "El comando sale del alcance normal."
        for never in (RiskKind.CREDENTIALS, RiskKind.PROTECTED):
            if never in risks:
                return _deny(never, reason)
        if RiskKind.ELEVATION in risks:
            return _deny(RiskKind.ELEVATION, "Necesita permisos de administrador; eso lo ejecutas tú.")
        if RiskKind.OUT_OF_SCOPE in risks:
            # Rutas fuera de los espacios o texto que no se puede verificar: no
            # hay decisión del usuario que lo vuelva seguro dentro de esta tarea.
            return _deny(RiskKind.OUT_OF_SCOPE, reason)
        # `risk` es el más grave de `risks`; la huella cubre el comando entero
        # (con su directorio), así que la aprobación cubre todos sus riesgos.
        grant = "cmd:" + _fingerprint(tool, _norm_path(cwd), command)
        return _escalate(verdict.risk, reason, grant)


def _loopback_origin(origin: str) -> bool:
    host = (urlsplit(origin).hostname or "").casefold()
    return host in ("127.0.0.1", "localhost", "::1")
