"""User-selected local browser connection; no profile discovery or activation."""
from __future__ import annotations

import json
import os
from pathlib import Path
import uuid

from asuna.hands.models import HandsError
from .popups import endpoint_from_file

BROWSERS = {
    "opera_gx": ("APPDATA", "Opera Software/Opera GX Stable", "opera"),
    "chrome": ("LOCALAPPDATA", "Google/Chrome/User Data", "chrome"),
    "edge": ("LOCALAPPDATA", "Microsoft/Edge/User Data", "edge"),
}


def browser_port_file(browser: str) -> Path:
    if not isinstance(browser, str) or browser not in BROWSERS:
        raise HandsError("invalid_args", "Elige un navegador de la lista.")
    variable, relative, _ = BROWSERS[browser]
    base = os.environ.get(variable)
    if not base or not Path(base).is_absolute():
        raise HandsError("browser_unavailable", "No encontré la carpeta de ese navegador.")
    return Path(base) / relative / "DevToolsActivePort"


def read_configuration(path: Path) -> dict | None:
    try:
        with path.open("rb") as handle:
            raw = handle.read(8193)
        if len(raw) > 8192:
            return None
        value = json.loads(raw)
        if not isinstance(value, dict) or type(value.get("version")) is not int or value["version"] != 1:
            return None
        if value.get("disabled") is True:
            return {"disabled": True}
        target = value.get("port_file")
        browser = value.get("browser")
        if not isinstance(browser, str) or browser not in BROWSERS or not isinstance(target, str):
            return None
        if not Path(target).is_absolute() or Path(target).name != "DevToolsActivePort":
            return None
        return value
    except (OSError, ValueError):
        return None


def save_configuration(path: Path, browser: str | None) -> Path | None:
    target = browser_port_file(browser) if browser is not None else None
    if target:
        try:
            endpoint_from_file(str(target))
        except (OSError, ValueError):
            raise HandsError("browser_unavailable", "Activa primero la conexión en el navegador y vuelve a pulsar «Guardar conexión».") from None
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name("popup-" + uuid.uuid4().hex + ".tmp")
    value = {"version": 1, "browser": browser, "port_file": str(target)} if target else {"version": 1, "disabled": True}
    try:
        temp.write_text(json.dumps(value), encoding="utf-8")
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)
    return target
