"""Entradas de los ejecutables congelados de ASUNA (C10.6).

`ASUNA.exe` (GUI, sin consola) usa `main_gui`; `asuna-consola.exe` usa
`main_consola` (la CLI completa, con su propio `--version` de argparse).

`main_gui` atiende `--version` y `--help` ANTES de importar Qt: sale sin
construir QApplication, sin resolver ubicaciones, sin abrir base, clave,
proveedor ni crear `data/`. HONESTIDAD: `ASUNA.exe` es `console=False`, así
que estos `print` NO son visibles al invocarlo desde una consola; el
contrato observable del ejecutable GUI es el código de salida 0 sin
efectos, más los recursos PE de versión y el tooltip de la bandeja
(`ASUNA <versión>`). La salida de texto observable vive en
`asuna-consola.exe --version`. Cualquier otra invocación arranca la
interfaz Desktop real.
"""

from __future__ import annotations

import sys

from asuna import __version__

_GUI_HELP = (
    "ASUNA — interfaz Desktop.\n"
    "\n"
    "Uso: ASUNA [--version] [--help]\n"
    "\n"
    "Sin argumentos arranca la interfaz. La gestión por consola (chat,\n"
    "recordatorios, memorias, autostart, scheduler) vive en asuna-consola."
)


def main_gui(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if "--version" in args:
        print(f"ASUNA {__version__}")
        return 0
    if "--help" in args or "-h" in args:
        print(_GUI_HELP)
        return 0
    from asuna.interfaces.desktop.app import run_desktop

    return run_desktop()


def main_consola(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args == ["--pdf-worker"]:
        from asuna.documents.worker import main as pdf_main
        return pdf_main()
    from asuna.interfaces.cli.main import main

    return main(argv)
