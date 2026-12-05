"""Adaptadores de Windows para Manos (UI Automation, Win32, procesos y archivos).

Nada de este paquete se importa fuera de Windows: la lógica general usa los
puertos de `asuna.hands.ports` y falla cerrada en otras plataformas."""

import os


def available() -> bool:
    return os.name == "nt"
