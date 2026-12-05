"""Inicio con Windows ADMINISTRADO por ASUNA (C10.5 + endurecimiento).

ASUNA se registra para arrancar con la sesión colocando un acceso directo
`ASUNA.lnk` en la carpeta de Inicio del usuario (sin admin, sin registro). El
acceso lleva un MARCADOR (`ASUNA-managed-v1`, en su descripción) que lo
identifica como nuestro.

Endurecimiento (auditoría):

- El destino es SIEMPRE el `ASUNA.exe` (la GUI) hermano dentro de la carpeta
  onedir, NUNCA `sys.executable` cuando este es `asuna-consola.exe`. El working
  directory es esa carpeta onedir.
- Solo tiene sentido en distribución CONGELADA. En desarrollo, `--on` se niega
  con un error tipado y jamás crea un acceso hacia `python.exe` ni al repo.
- Si `APPDATA` falta o está vacío, falla de forma tipada; jamás construye una
  ruta relativa al directorio de trabajo.
- `--on` considera CONFLICTO todo acceso existente que no coincida a la vez en:
  no reparse/symlink, marcador exacto, destino exacto y working dir esperado (si
  puede leerse). No sobrescribe un acceso ajeno, un enlace, ni uno con destino
  distinto.
- `--off` re-valida marcador y destino DENTRO del backend, justo antes de
  borrar: un acceso cambiado entre la lectura de Python y el borrado nunca se
  elimina (cierra la ventana TOCTOU).

La creación/lectura/borrado real del `.lnk` la hace un script PowerShell
ESTÁTICO (`autostart.ps1`), con parámetros como DATOS (nunca código interpolado).
La POLÍTICA vive aquí, con backend y carpeta de Inicio inyectables, para probarse
sin tocar la carpeta real ni crear accesos verdaderos.
"""

from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from asuna.config.locations import is_frozen

MARKER = "ASUNA-managed-v1"
SHORTCUT_NAME = "ASUNA.lnk"
GUI_EXE_NAME = "ASUNA.exe"

_PS1 = Path(__file__).resolve().parent / "autostart.ps1"


class AutostartUnavailableError(RuntimeError):
    """No se puede administrar el inicio con Windows en este contexto (p. ej.
    ejecución en desarrollo o falta de APPDATA). Mensaje SEGURO, sin rutas
    sensibles."""


def _normcase(value: str) -> str:
    """Normaliza una ruta para comparar sin falsos negativos por mayúsculas o
    separadores (relevante en Windows)."""
    return os.path.normcase(os.path.normpath(value.strip())) if value else ""


@dataclass(frozen=True)
class ShortcutInfo:
    """Lo que un backend sabe de un acceso directo existente. `working_dir`
    vacío significa "no legible": no se usa para descartar coincidencia."""

    target: str
    description: str  # aquí vive el marcador
    is_link_or_reparse: bool
    working_dir: str = ""


class ShortcutBackend(Protocol):
    def read(self, path: Path) -> ShortcutInfo | None:
        """Lee el acceso en `path`; None si no existe. Marca `is_link_or_reparse`
        SIN seguir el enlace."""

    def write(
        self,
        path: Path,
        *,
        target: str,
        working_dir: str,
        description: str,
        arguments: str = "",
    ) -> None: ...

    def delete(
        self,
        path: Path,
        *,
        expected_target: str,
        expected_description: str,
        expected_working_dir: str = "",
    ) -> bool:
        """Borra el acceso SOLO si, RE-VALIDADO justo antes de borrar, sigue
        siendo nuestro (no enlace/reparse, marcador y destino esperados).
        Devuelve True si lo borró; False si cambió o no coincide."""


def resolve_gui_target(*, frozen: bool, executable: Path) -> tuple[str, str]:
    """Devuelve (destino ASUNA.exe, working dir onedir) para el acceso, o lanza
    `AutostartUnavailableError` en desarrollo. El destino es SIEMPRE el
    `ASUNA.exe` hermano del ejecutable actual (aunque este sea
    `asuna-consola.exe`); el working dir es la carpeta onedir que los contiene.
    Puro: no toca el disco (no se resuelven enlaces)."""
    if not frozen:
        raise AutostartUnavailableError(
            "El inicio con Windows solo está disponible en la app instalada, "
            "no en modo desarrollo."
        )
    onedir = Path(executable).parent
    gui = onedir / GUI_EXE_NAME
    return str(gui), str(onedir)


class AutostartManager:
    """Política del inicio con Windows. Backend y carpeta de Inicio inyectables."""

    def __init__(
        self,
        *,
        startup_dir: Path,
        target: str,
        working_dir: str,
        backend: ShortcutBackend,
        arguments: str = "",
    ) -> None:
        self._startup_dir = Path(startup_dir)
        self._target = target
        self._working_dir = working_dir
        self._backend = backend
        self._arguments = arguments

    @property
    def shortcut_path(self) -> Path:
        return self._startup_dir / SHORTCUT_NAME

    def _is_ours(self, info: ShortcutInfo) -> bool:
        """Nuestro acceso: no es enlace/reparse, marcador exacto, destino igual y
        —si el working dir es legible— también igual."""
        if info.is_link_or_reparse:
            return False
        if info.description.strip() != MARKER:
            return False
        if _normcase(info.target) != _normcase(self._target):
            return False
        if info.working_dir and _normcase(info.working_dir) != _normcase(
            self._working_dir
        ):
            return False
        return True

    def status(self) -> str:
        """'enabled' (nuestro acceso presente), 'off' (ausente) o 'foreign'
        (existe algo con ese nombre que NO es nuestro). No modifica nada."""
        info = self._backend.read(self.shortcut_path)
        if info is None:
            return "off"
        return "enabled" if self._is_ours(info) else "foreign"

    def enable(self) -> str:
        """Instala/actualiza NUESTRO acceso. Idempotente. Es CONFLICTO cualquier
        acceso existente que no sea nuestro (enlace/reparse, marcador, destino o
        working dir distintos): se deja intacto y se devuelve 'conflict'."""
        info = self._backend.read(self.shortcut_path)
        if info is not None and not self._is_ours(info):
            return "conflict"
        self._startup_dir.mkdir(parents=True, exist_ok=True)
        self._backend.write(
            self.shortcut_path,
            target=self._target,
            working_dir=self._working_dir,
            description=MARKER,
            arguments=self._arguments,
        )
        return "enabled"

    def disable(self) -> str:
        """Elimina el acceso SOLO si es nuestro. El backend RE-VALIDA marcador y
        destino justo antes de borrar (cierra el TOCTOU): si cambió entre la
        lectura y el borrado, no se borra. 'already_off' si no existe;
        'left_foreign' si no es nuestro o cambió."""
        info = self._backend.read(self.shortcut_path)
        if info is None:
            return "already_off"
        if not self._is_ours(info):
            return "left_foreign"
        deleted = self._backend.delete(
            self.shortcut_path,
            expected_target=self._target,
            expected_description=MARKER,
            expected_working_dir=self._working_dir,
        )
        return "disabled" if deleted else "left_foreign"


class PowerShellShortcutBackend:
    """Backend real: `autostart.ps1` estático + WScript.Shell. La detección de
    enlaces/reparse la hace Python con `lstat` (sin seguir). Certificación en
    Windows por smoke manual; la suite usa un backend falso."""

    def _link_or_reparse(self, path: Path) -> bool | None:
        """True si es enlace/reparse, False si es archivo normal, None si no
        existe."""
        try:
            st = path.lstat()
        except OSError:
            return None
        import stat as _stat

        reparse = getattr(_stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        attributes = getattr(st, "st_file_attributes", 0)
        return bool(_stat.S_ISLNK(st.st_mode) or (attributes & reparse))

    def read(self, path: Path) -> ShortcutInfo | None:
        link = self._link_or_reparse(path)
        if link is None:
            return None
        if link:
            return ShortcutInfo(
                target="", description="", is_link_or_reparse=True, working_dir=""
            )
        out = self._run("Read", path)
        target, description, working_dir = "", "", ""
        for line in out.splitlines():
            if line.startswith("TARGET="):
                target = line[len("TARGET=") :]
            elif line.startswith("DESCRIPTION="):
                description = line[len("DESCRIPTION=") :]
            elif line.startswith("WORKINGDIR="):
                working_dir = line[len("WORKINGDIR=") :]
        return ShortcutInfo(
            target=target,
            description=description,
            is_link_or_reparse=False,
            working_dir=working_dir,
        )

    def write(
        self,
        path: Path,
        *,
        target: str,
        working_dir: str,
        description: str,
        arguments: str = "",
    ) -> None:
        self._run(
            "Write",
            path,
            "-Target",
            target,
            "-WorkingDirectory",
            working_dir,
            "-Description",
            description,
            "-Arguments",
            arguments,
        )

    def delete(
        self,
        path: Path,
        *,
        expected_target: str,
        expected_description: str,
        expected_working_dir: str = "",
    ) -> bool:
        # Enlace/reparse: jamás se borra a través de él.
        if self._link_or_reparse(path):
            return False
        # El script re-lee el .lnk y solo borra si marcador y destino coinciden.
        out = self._run(
            "Delete",
            path,
            "-Target",
            expected_target,
            "-Description",
            expected_description,
        )
        return "DELETED" in out.splitlines()

    def _run(self, action: str, path: Path, *extra: str) -> str:
        result = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(_PS1),
                "-Action",
                action,
                "-Path",
                str(path),
                *extra,
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        return result.stdout


def default_startup_dir(environ: dict[str, str] | None = None) -> Path:
    """Carpeta de Inicio del usuario en Windows (sin admin). Falla tipado si
    APPDATA falta o está vacío: JAMÁS construye una ruta relativa al cwd."""
    env = environ if environ is not None else os.environ
    appdata = env.get("APPDATA", "").strip()
    if not appdata:
        raise AutostartUnavailableError(
            "No se pudo determinar la carpeta de Inicio: falta la variable "
            "de entorno APPDATA."
        )
    return (
        Path(appdata)
        / "Microsoft"
        / "Windows"
        / "Start Menu"
        / "Programs"
        / "Startup"
    )


def default_manager(startup_dir: Path | None = None) -> AutostartManager:
    """Manager real: destino = `ASUNA.exe` hermano, working dir = carpeta onedir.
    Lanza `AutostartUnavailableError` en desarrollo o sin APPDATA."""
    target, working_dir = resolve_gui_target(
        frozen=is_frozen(), executable=Path(sys.executable)
    )
    return AutostartManager(
        startup_dir=startup_dir if startup_dir is not None else default_startup_dir(),
        target=target,
        working_dir=working_dir,
        backend=PowerShellShortcutBackend(),
    )
