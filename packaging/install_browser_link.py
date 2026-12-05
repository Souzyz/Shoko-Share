"""Instala el host del usuario actual. No toca perfiles ni instala a escondidas la extensión."""
from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys


def install(repo: Path) -> dict:
    import winreg

    repo = repo.resolve()
    extension = repo / "integrations/shoko_browser"
    manifest = json.loads((extension / "manifest.json").read_text("utf-8"))
    digest = hashlib.sha256(base64.b64decode(manifest["key"])).hexdigest()[:32]
    extension_id = "".join(chr(ord("a") + int(c, 16)) for c in digest)
    target = Path(os.environ["LOCALAPPDATA"]) / "Programs/Shoko/BrowserLink"
    target.mkdir(parents=True, exist_ok=True)
    compiler = Path(os.environ["WINDIR"]) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
    output = target / "ShokoBrowserHost.exe"
    subprocess.run([str(compiler), "/nologo", "/target:exe", f"/out:{output}",
                    "/reference:System.Web.Extensions.dll", str(repo / "packaging/ShokoBrowserHost.cs")],
                   check=True, capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
    runtime = {"repo": str(repo), "extension_id": extension_id}
    (target / "host-runtime.json").write_text(json.dumps(runtime, indent=2), "utf-8")
    host = target / "com.shoko.manos.json"
    host.write_text(json.dumps({"name": "com.shoko.manos", "description": "Manos de Shoko",
                               "path": str(output), "type": "stdio",
                               "allowed_origins": [f"chrome-extension://{extension_id}/"]}, indent=2), "utf-8")
    # Opera uses Chrome's native messaging registration. Edge has its own key.
    changes = []
    for browser in ("Google\\Chrome", "Microsoft\\Edge"):
        key = rf"Software\{browser}\NativeMessagingHosts\com.shoko.manos"
        previous = None
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as opened:
                previous = winreg.QueryValue(opened, None)
        except FileNotFoundError:
            pass
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, key) as opened:
            winreg.SetValueEx(opened, "", 0, winreg.REG_SZ, str(host))
        changes.append({"key": key, "previous": previous})
    receipt = target / "installation.json"
    if not receipt.exists():
        receipt.write_text(json.dumps({"extension": str(extension), "registry": changes}, indent=2), "utf-8")
    return {"host_installed": True, "extension_id": extension_id, "extension_folder": str(extension),
            "extension_enabled": False}


if __name__ == "__main__":
    print(json.dumps(install(Path(__file__).resolve().parents[1]), ensure_ascii=False))
