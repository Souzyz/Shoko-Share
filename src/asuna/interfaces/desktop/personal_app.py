"""Una entrada diaria de Shoko enlazada al checkout, sin copias de su código.

El manifiesto local solo guarda rutas; la configuración, datos y secretos siguen
en sus ubicaciones actuales. Actualizar fuente requiere volver a abrir Shoko.
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
from pathlib import Path
import subprocess
import sys
import time


def read_configuration(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict) or data.get("format") != 1:
        raise ValueError("La configuración de Shoko no tiene un formato válido.")
    for key in ("repo", "avatar"):
        if not isinstance(data.get(key), str) or not Path(data[key]).is_absolute():
            raise ValueError("Las ubicaciones de Shoko deben ser absolutas.")
    repo, avatar = Path(data["repo"]).resolve(), Path(data["avatar"]).resolve()
    import asuna
    if not Path(asuna.__file__).resolve().is_relative_to(repo / "src"):
        raise ValueError("El código cargado no pertenece a la instalación elegida.")
    if not avatar.is_file():
        raise ValueError("No encontré el avatar configurado de Shoko.")
    if data.get("display", "") not in ("", "arzopa"):
        raise ValueError("La preferencia de pantalla no es válida.")
    if data.get("display"):
        marker = avatar.with_name("shoko-display-v1.json")
        if not marker.is_file() or json.loads(marker.read_text("utf-8")) != {"version": 1}:
            raise ValueError("Este avatar no admite la pantalla dedicada.")
    mode = data.get("browser_mode", "dedicated")
    if mode not in ("dedicated", "personal"):
        raise ValueError("La conexión del navegador no es válida.")
    return {"repo": repo, "avatar": avatar, "display": data.get("display", ""), "browser_mode": mode}


def configure_process(configuration: dict) -> None:
    """El proveedor y la visión usan la configuración normal de Shoko.

    El acceso instala rutas y presentación; no sobreescribe elecciones de
    modelo del entorno o .env al reiniciar.
    """
    os.environ["ASUNA_AVATAR_EXE"] = str(configuration["avatar"])
    os.environ["ASUNA_HANDS__BROWSER_MODE"] = configuration.get("browser_mode", "dedicated")
    if configuration["display"]:
        os.environ["ASUNA_AVATAR_DISPLAY"] = configuration["display"]
    else:
        os.environ.pop("ASUNA_AVATAR_DISPLAY", None)
    os.chdir(configuration["repo"])


def runtime_ready() -> bool:
    connection = http.client.HTTPConnection("127.0.0.1", 11434, timeout=0.5)
    try:
        connection.request("GET", "/api/version")
        response = connection.getresponse()
        body = response.read(4097)
        return (response.status == 200 and len(body) <= 4096
                and isinstance(json.loads(body).get("version"), str))
    except (OSError, http.client.HTTPException, ValueError, AttributeError):
        return False
    finally:
        connection.close()


def ensure_local_runtime() -> bool:
    if runtime_ready():
        return True
    executable = Path(os.environ.get("LOCALAPPDATA", "")) / "Programs/Ollama/ollama.exe"
    if not executable.is_absolute() or not executable.is_file():
        return False
    try:
        child = subprocess.Popen(
            [str(executable), "serve"],
            env={**os.environ, "OLLAMA_HOST": "127.0.0.1:11434"},
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except OSError:
        return False
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if runtime_ready():
            return True
        if child.poll() is not None:
            return False
        time.sleep(0.2)
    return False


def inspect_installation(configuration: dict) -> dict:
    """Lee ajustes, sin abrir Qt, la base ni el proveedor y sin usar la red."""
    import asuna
    from asuna.config.factory import build_settings
    from asuna.config.locations import current_locations

    locations = current_locations()
    settings = build_settings(locations)
    return {"ready": True, "source": str(Path(asuna.__file__).resolve()),
            "python": sys.executable, "repo": str(configuration["repo"]),
            "avatar": str(configuration["avatar"]), "display": configuration["display"],
            "provider": settings.llm.provider,
            "local_model": settings.local.effective_profile().model,
            "data_dir": str(locations.data_dir.resolve()),
            "persona_dir": str(locations.persona_dir.resolve()),
            "updates": "in-app-restart"}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="Shoko")
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--check", type=Path, metavar="REPORT")
    args = parser.parse_args(argv)
    args.config = args.config.resolve()
    try:
        configuration = read_configuration(args.config)
        configure_process(configuration)
        if args.check:
            args.check.write_text(json.dumps(inspect_installation(configuration), ensure_ascii=False, indent=2),
                                  encoding="utf-8")
            return 0
        if sys.platform == "win32":
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Shoko.Desktop")
        if not ensure_local_runtime() and sys.platform == "win32":
            import ctypes
            ctypes.windll.user32.MessageBoxW(None,
                "No pude iniciar Ollama. Abre Ollama para usar las funciones que necesitan el modelo local. "
                "Tu proveedor de conversación sigue siendo el configurado.",
                "Shoko · modelo local no disponible", 0x30)
        from asuna.interfaces.desktop.updates import SourceUpdate
        update = SourceUpdate(configuration["repo"])
        from asuna.interfaces.desktop.app import run_desktop
        resume = os.environ.pop("SHOKO_RESUME_SESSION", None)
        result = run_desktop(updates=update, resume_session=resume)
        if result == 0 and update.requested:
            environment = dict(os.environ)
            if update.session:
                environment["SHOKO_RESUME_SESSION"] = update.session
            subprocess.Popen([sys.executable, "-B", str(configuration["repo"] / "packaging" / "start_shoko.pyw"),
                              "--config", str(args.config.resolve())], cwd=configuration["repo"],
                             env=environment, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return result
    except Exception as error:
        # Solo clase y mensaje fijo: no volcar configuración ni credenciales.
        if args.check:
            args.check.write_text(json.dumps({"ready": False, "error": type(error).__name__}), encoding="utf-8")
        elif sys.platform == "win32":
            import ctypes
            ctypes.windll.user32.MessageBoxW(None,
                "No pude abrir Shoko. Comprueba que el proyecto y el avatar siguen en sus carpetas "
                "o vuelve a instalar el acceso de Shoko.\nDetalle: " + type(error).__name__, "Shoko", 0x10)
        return 1
