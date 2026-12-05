"""Entrada del ejecutable GUI congelado `ASUNA.exe` (C10.6).

Delega en `asuna.interfaces.desktop.launcher.main_gui`: `--version`/`--help`
responden ANTES de importar Qt; sin argumentos arranca la interfaz Desktop.
"""

import sys

from asuna.interfaces.desktop.launcher import main_gui

if __name__ == "__main__":
    sys.exit(main_gui())
