"""Emite el recurso de versión de Windows (VSVersionInfo) desde la ÚNICA
fuente de verdad (`asuna.__version__`), para que el ejecutable reporte la
misma versión que la CLI, la metadata del paquete y la interfaz.

Uso (lo invoca build.ps1 dentro del venv de build):

    python packaging/emitir_version_info.py --nombre ASUNA.exe --salida <ruta>
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

_PLANTILLA = """# UTF-8
# Recurso de versión de Windows generado desde asuna.__version__ (no editar).
VSVersionInfo(
  ffi=FixedFileInfo(
    filevers={tupla},
    prodvers={tupla},
    mask=0x3F,
    flags=0x0,
    OS=0x40004,
    fileType=0x1,
    subtype=0x0,
    date=(0, 0),
  ),
  kids=[
    StringFileInfo(
      [
        StringTable(
          '040A04B0',
          [
            StringStruct('CompanyName', 'Proyecto ASUNA (privado)'),
            StringStruct('FileDescription', 'ASUNA - asistente personal'),
            StringStruct('FileVersion', '{version}'),
            StringStruct('InternalName', '{nombre}'),
            StringStruct('OriginalFilename', '{nombre}'),
            StringStruct('ProductName', 'ASUNA'),
            StringStruct('ProductVersion', '{version}'),
          ],
        )
      ]
    ),
    VarFileInfo([VarStruct('Translation', [1034, 1200])]),
  ],
)
"""


def render(version: str, nombre: str) -> str:
    parts = [int(piece) for piece in version.split(".")]
    while len(parts) < 4:
        parts.append(0)
    return _PLANTILLA.format(
        tupla=tuple(parts[:4]), version=version, nombre=nombre
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--nombre", required=True)
    parser.add_argument("--salida", required=True)
    args = parser.parse_args(argv)

    from asuna import __version__

    destino = Path(args.salida)
    destino.parent.mkdir(parents=True, exist_ok=True)
    destino.write_text(render(__version__, args.nombre), encoding="utf-8")
    print(f"{args.nombre}: version {__version__} -> {destino.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
