"""Smoke REAL del autostart `.lnk` (C10.7), TOTALMENTE automatizado y sin
tocar la carpeta de Inicio real: `APPDATA` apunta a una carpeta DESECHABLE,
así el `asuna-consola.exe` congelado crea/lee/borra un `.lnk` VERDADERO (vía
el backend PowerShell real y `resolve_gui_target` congelado → `ASUNA.exe`
hermano) dentro del perfil temporal. OPT-IN doble + onedir auditado.

    ASUNA_SMOKE_CONFIRM=1 ASUNA_SMOKE_EXE=<onedir> \
        pytest -s -m desktop_smoke tests/test_desktop_autostart_smoke.py

Matriz completa: docs/desktop_smokes.md.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from smoke_desktop_util import (
    correr_consola,
    entorno_desechable,
    onedir_auditado,
    requiere_doble_candado,
)

pytestmark = pytest.mark.desktop_smoke


def test_autostart_lnk_real_en_perfil_desechable(tmp_path: Path) -> None:
    requiere_doble_candado()
    onedir = onedir_auditado()
    env = entorno_desechable(tmp_path)
    lnk = (
        Path(env["APPDATA"])
        / "Microsoft"
        / "Windows"
        / "Start Menu"
        / "Programs"
        / "Startup"
        / "ASUNA.lnk"
    )
    try:
        estado = correr_consola(onedir, ["autostart", "--status"], env)
        assert estado.returncode == 0, estado.stderr
        assert "desactivado" in estado.stdout

        encendido = correr_consola(onedir, ["autostart", "--on"], env)
        assert encendido.returncode == 0, encendido.stderr
        assert "Listo" in encendido.stdout
        assert lnk.is_file(), "no se creó el .lnk real en el perfil desechable"
        assert not lnk.is_symlink()

        estado = correr_consola(onedir, ["autostart", "--status"], env)
        assert estado.returncode == 0
        assert "ACTIVADO" in estado.stdout

        apagado = correr_consola(onedir, ["autostart", "--off"], env)
        assert apagado.returncode == 0, apagado.stderr
        assert "ya no arrancará" in apagado.stdout
        assert not lnk.exists(), "el .lnk administrado no se eliminó"

        estado = correr_consola(onedir, ["autostart", "--status"], env)
        assert estado.returncode == 0
        assert "desactivado" in estado.stdout
        print("EVIDENCIA: ciclo on→status→off del .lnk real en perfil desechable.")
    finally:
        # Limpieza determinista aunque una aserción intermedia falle.
        if lnk.exists() and not lnk.is_symlink():
            lnk.unlink()
