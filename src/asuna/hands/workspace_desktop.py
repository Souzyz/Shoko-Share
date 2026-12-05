"""Comprobar la carpeta que muestran Explorador y VS Code, sin escribir en sus UI."""
from __future__ import annotations

import ntpath

from asuna.hands.models import UiSnapshot
from asuna.hands.spotify import descendants, norm


def editor_shows_folder(snapshot: UiSnapshot, folder: str) -> bool:
    # VS Code expone la ruta completa bajo cada fila del explorador de archivos.
    # El título de ventana por sí solo confunde carpetas con el mismo nombre.
    roots = [e for e in snapshot.elements if e.role == "tree" and not e.offscreen
             and norm(e.name) in ("files explorer", "explorador de archivos")]
    if len(roots) != 1:
        return False
    nodes = descendants(snapshot, roots[0])
    rows = {e.ref for e in nodes if e.role == "treeitem" and e.parent == roots[0].ref}
    wanted = ntpath.normcase(ntpath.normpath(folder))
    return any(e.role == "group" and e.parent in rows and not e.offscreen
               and ntpath.isabs(e.name) and ntpath.normcase(ntpath.dirname(e.name)) == wanted
               for e in nodes)
