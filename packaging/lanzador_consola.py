"""Entrada del ejecutable de consola congelado `asuna-consola.exe` (C10.6).

Delega en la CLI completa de ASUNA (chat, scheduler, reminders, memories,
autostart, desktop, `--version`).
"""

import sys

from asuna.interfaces.desktop.launcher import main_consola

if __name__ == "__main__":
    sys.exit(main_consola())
