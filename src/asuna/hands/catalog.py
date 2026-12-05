"""Catálogo cerrado de aplicaciones que una tarea puede abrir o controlar.

Shoko no ejecuta nombres arbitrarios que vengan del modelo o de una página:
abre solo aplicaciones de este catálogo, por ruta resuelta en esta máquina.
El catálogo también fija qué ventanas admiten ENTRADA gráfica (escribir,
teclas, clics) y cuáles no, para que la interfaz gráfica no sirva de atajo
para saltarse las rutas de terminal, archivos, navegador o comunicación:

- Terminales y consolas: los comandos van por la ruta de terminal.
- Explorador de archivos: las operaciones van por la ruta de archivos.
- Navegadores normales del usuario: la web va por el navegador dedicado de Shoko.
- Correo, mensajería, gestores de contraseñas, configuración del sistema,
  editor del registro y Shoko misma: nunca reciben entrada de Manos.

Colocar ventanas (mover, redimensionar, maximizar) no es entrada: se permite
sobre cualquier ventana que no sea de Shoko, dentro de una tarea de escritorio.
"""

from __future__ import annotations

import os
import sys
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

AppKind = Literal["gui", "browser", "editor", "terminal", "explorer"]


@dataclass(frozen=True)
class AppEntry:
    app_id: str
    label: str  # nombre visible en español
    aliases: tuple[str, ...]  # formas normalizadas (sin acentos, minúsculas)
    kind: AppKind
    process_names: tuple[str, ...] = ()
    class_names: tuple[str, ...] = ()
    title_hints: tuple[str, ...] = ()
    gui_input: bool = False  # admite escribir/teclas/clics de Manos
    # True solo cuando existe un recorrido real verificado desde Shoko.
    verified: bool = False
    reuse_window: bool = False  # aplicaciones de una sola instancia
    candidates: tuple[str, ...] = field(default=(), repr=False)

    def resolve(self) -> tuple[str, tuple[str, ...]] | None:
        """Ruta ejecutable y argumentos en ESTA máquina, o None."""
        if self.app_id == "sample":
            exe = Path(sys.executable)
            # pythonw evita una consola; se prefiere si existe junto al intérprete.
            windowed = exe.with_name("pythonw.exe")
            chosen = windowed if windowed.is_file() else exe
            return str(chosen), ("-X", "utf8", "-m", "asuna.hands.windows.sample_app")
        for raw in self.candidates:
            path = Path(os.path.expandvars(raw))
            if path.is_file():
                return str(path), ()
        return None


def _env(name: str, default: str) -> str:
    return os.environ.get(name, default)


CATALOG: tuple[AppEntry, ...] = (
    AppEntry(
        app_id="spotify", label="Spotify", aliases=("spotify",), kind="gui",
        # Abrir, observar y acomodar. No habilitar clics genéricos sobre
        # compartir, cuentas o compras por incorporar esta aplicación.
        process_names=("spotify.exe",), gui_input=False, reuse_window=True,
        # Apertura y reutilización desde el chat Qt, 2026-09-23.
        verified=True,
        candidates=(r"%APPDATA%\Spotify\Spotify.exe",
                    r"%LOCALAPPDATA%\Microsoft\WindowsApps\Spotify.exe"),
    ),
    AppEntry(
        app_id="sample", label="Aplicación de prueba de Shoko",
        aliases=("aplicacion de prueba", "app de prueba", "aplicacion de pruebas",
                 "programa de prueba", "test app", "sample app", "aplicacion de prueba de shoko"),
        kind="gui", class_names=("ShokoSampleApp",), gui_input=True,
        title_hints=("Aplicación de prueba de Shoko",),
        # Recorrido real desde Shoko el 2026-09-22 (ASUNA_MANOS_001\entrega1-real-2).
        verified=True,
    ),
    AppEntry(
        app_id="notepad", label="Bloc de notas",
        aliases=("bloc de notas", "block de notas", "notepad", "blog de notas"),
        kind="gui", process_names=("notepad.exe",), gui_input=True,
        candidates=(r"%SystemRoot%\System32\notepad.exe",),
    ),
    AppEntry(
        app_id="calculator", label="Calculadora",
        aliases=("calculadora", "calculator", "calc"),
        # La ventana visible es un marco de ApplicationFrameHost; el anfitrión
        # informa el proceso de la app que aloja (CalculatorApp.exe).
        kind="gui", process_names=("calculatorapp.exe",),
        title_hints=("Calculadora", "Calculator"), gui_input=True,
        candidates=(r"%SystemRoot%\System32\calc.exe",),
    ),
    AppEntry(
        app_id="explorer", label="Explorador de archivos",
        aliases=("explorador de archivos", "explorador", "file explorer", "explorer",
                 "mis archivos"),
        kind="explorer", process_names=("explorer.exe",), class_names=("CabinetWClass",),
        candidates=(r"%SystemRoot%\explorer.exe",),
    ),
    AppEntry(
        app_id="browser", label="Navegador de Shoko",
        aliases=("navegador", "el navegador", "browser", "internet", "edge",
                 "microsoft edge", "chrome", "google chrome", "explorador de internet",
                 "internet explorer", "navegador de internet", "navegador web", "web browser",
                 "mi navegador", "my browser", "opera", "opera gx"),
        kind="browser",
        # Búsqueda y apertura reales desde Shoko (Edge 153, perfil propio) el
        # 2026-09-22 (ASUNA_MANOS_001\entregas23-real-4). Chrome: sin recorrer.
        verified=True,
    ),
    AppEntry(
        app_id="vscode", label="Visual Studio Code",
        aliases=("vs code", "vscode", "visual studio code", "code", "editor de codigo"),
        kind="editor", process_names=("code.exe",),
        candidates=(r"%LOCALAPPDATA%\Programs\Microsoft VS Code\Code.exe",
                    r"%ProgramFiles%\Microsoft VS Code\Code.exe"),
    ),
    AppEntry(
        app_id="terminal", label="Terminal de Windows",
        aliases=("terminal", "terminal de windows", "windows terminal",
                 "powershell", "simbolo del sistema", "cmd"),
        kind="terminal", process_names=("windowsterminal.exe",),
        candidates=(r"%LOCALAPPDATA%\Microsoft\WindowsApps\wt.exe",),
    ),
)

# Procesos que alojan ventanas de MUCHAS aplicaciones: su PID nunca cuenta
# como «propio de la tarea» (la propiedad se registra por HWND).
SHARED_HOST_PROCESSES: frozenset[str] = frozenset({
    "applicationframehost.exe", "explorer.exe", "dllhost.exe", "svchost.exe", "runtimebroker.exe",
    "shellexperiencehost.exe", "startmenuexperiencehost.exe", "textinputhost.exe",
})

# Procesos cuyas ventanas NUNCA reciben entrada gráfica de Manos, aunque el usuario
# las nombre: evitarían la política de otra ruta o tocarían comunicación,
# credenciales o configuración del sistema.
GUI_INPUT_DENYLIST: frozenset[str] = frozenset({
    # terminales y consolas
    "cmd.exe", "conhost.exe", "openconsole.exe", "powershell.exe", "pwsh.exe",
    "windowsterminal.exe", "wt.exe", "bash.exe", "wsl.exe", "mintty.exe",
    # sistema de archivos, sistema y seguridad
    "explorer.exe", "regedit.exe", "taskmgr.exe", "mmc.exe", "systemsettings.exe",
    "control.exe", "consent.exe", "credentialuibroker.exe", "lockapp.exe",
    "securityhealthsystray.exe", "secHealthui.exe".lower(), "msiexec.exe",
    # marcos compartidos: si el anfitrión no resolvió la app alojada, no se toca
    "applicationframehost.exe", "dllhost.exe", "svchost.exe", "runtimebroker.exe",
    "shellexperiencehost.exe", "startmenuexperiencehost.exe", "textinputhost.exe",
    # navegadores del usuario (la web va por el navegador dedicado, por CDP)
    "msedge.exe", "chrome.exe", "opera.exe", "opera_gx.exe", "firefox.exe", "brave.exe",
    "vivaldi.exe", "iexplore.exe",
    # correo y mensajería (comunicación externa)
    "outlook.exe", "olk.exe", "hxoutlook.exe", "thunderbird.exe", "ms-teams.exe", "teams.exe",
    "discord.exe", "whatsapp.exe", "telegram.exe", "slack.exe", "signal.exe", "zoom.exe",
    # contraseñas
    "1password.exe", "bitwarden.exe", "keepass.exe", "keepassxc.exe", "lastpass.exe",
    # editores con terminal integrada (se trabaja por la ruta de código)
    "code.exe", "cursor.exe", "devenv.exe", "idea64.exe", "pycharm64.exe",
    # Unity/Player del avatar de Shoko (se protege además por PID)
    "unity.exe",
})


def normalize(text: str) -> str:
    """Minúsculas sin acentos ni signos repetidos, para comparar alias."""
    decomposed = unicodedata.normalize("NFKD", text.casefold())
    plain = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return " ".join(plain.replace("«", " ").replace("»", " ").split())


def by_id(app_id: str) -> AppEntry | None:
    for entry in CATALOG:
        if entry.app_id == app_id:
            return entry
    return None


def find_app(text: str) -> AppEntry | None:
    """El alias MÁS LARGO contenido en el texto normalizado (palabra completa)."""
    norm = f" {normalize(text)} "
    best: tuple[int, AppEntry] | None = None
    for entry in CATALOG:
        for alias in entry.aliases:
            if f" {alias} " in norm and (best is None or len(alias) > best[0]):
                best = (len(alias), entry)
    return best[1] if best else None


def gui_input_allowed(process: str, *, task_pids: frozenset[int] = frozenset(), pid: int = 0,
                      selected_window: bool = False) -> bool:
    """¿Admite esta ventana entrada gráfica de Manos?

    Lo decide el PROCESO dueño, observado por el anfitrión en el momento de
    actuar, no el nombre que diga el modelo o la página."""
    name = process.casefold()
    if name in GUI_INPUT_DENYLIST:
        return False
    if selected_window and name:
        return True  # The policy must match the complete per-task window identity first.
    for entry in CATALOG:
        if name in entry.process_names:
            return entry.gui_input
    # La aplicación de prueba es un python(w).exe lanzado por la propia tarea.
    if name in ("python.exe", "pythonw.exe"):
        return pid in task_pids
    # Otras aplicaciones: solo las que esta tarea abrió (ninguna fuera del catálogo hoy).
    return pid in task_pids
