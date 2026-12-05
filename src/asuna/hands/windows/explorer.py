"""Lectura acotada de la carpeta activa de una ventana del Explorador."""
from __future__ import annotations

import json
import os
import re
import subprocess

_QUERY = (
    "$ErrorActionPreference='Stop';"
    "[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
    "$w=(New-Object -ComObject Shell.Application).Windows();"
    "$out=@();"
    "foreach($i in $w){ try { if([int64]$i.HWND -eq __HWND__){"
    " $out+=[pscustomobject]@{ path=$i.Document.Folder.Self.Path; name=$i.LocationName } } } catch {} };"
    "ConvertTo-Json -InputObject @($out) -Compress"
)


def folder_of(hwnd: int, title: str) -> str | None:
    script = _QUERY.replace("__HWND__", str(int(hwnd)))
    try:
        done = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                              capture_output=True, timeout=10, creationflags=0x08000000)
        if done.returncode:
            return None
        items = json.loads(done.stdout.decode("utf-8", "replace") or "[]")
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if isinstance(items, dict):
        items = [items]
    if not isinstance(items, list):
        return None
    candidates = [i for i in items if isinstance(i, dict) and isinstance(i.get("path"), str)
                  and re.match(r"^[A-Za-z]:\\", i["path"]) and os.path.isdir(i["path"])]
    if len(candidates) > 1:
        active = [i for i in candidates if str(i.get("name") or "") and title.startswith(str(i["name"]))]
        candidates = active if len(active) == 1 else []
    return candidates[0]["path"] if len(candidates) == 1 else None
