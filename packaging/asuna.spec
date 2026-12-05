# -*- mode: python ; coding: utf-8 -*-
"""Spec VERSIONADO del empaquetado Windows de ASUNA (C10.6).

Onedir único con DOS ejecutables, conforme al contrato real de autostart.py
(`resolve_gui_target`: destino = `ASUNA.exe` hermano; working dir = onedir):

- `ASUNA.exe` — GUI (sin consola), icono `asuna.ico`.
- `asuna-consola.exe` — CLI completa (consola), mismo icono.

Los datos del paquete (defaults.yaml, migraciones SQL, scripts .ps1, Persona
de FÁBRICA y los assets del icono) entran por `collect_data_files("asuna")`
bajo la MISMA ruta relativa del paquete: `resources.resolve_assets_dir` los
encuentra vía `sys._MEIPASS` sin lógica duplicada. `tzdata` viaja completo
(zoneinfo congelado en Windows). Jamás se incluyen `.env`, claves, bases
SQLite, logs, `data/`, backups ni pruebas: la Analysis parte de los
lanzadores y de la wheel instalada en el venv de build, donde nada de eso
existe.

Los recursos de versión de Windows se generan desde `asuna.__version__`
(build.ps1 exporta ASUNA_VERSION_INFO_GUI / ASUNA_VERSION_INFO_CONSOLA).
UPX deshabilitado: reproducibilidad y cero sorpresas con antivirus.
"""

import os
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, copy_metadata

SPEC_DIR = Path(SPECPATH).resolve()  # noqa: F821 - lo define PyInstaller
REPO = SPEC_DIR.parent
ICONO = str(
    REPO / "src" / "asuna" / "interfaces" / "desktop" / "assets" / "asuna.ico"
)

datas = collect_data_files("asuna") + collect_data_files("tzdata")
for math_package in ("ziamath", "ziafont", "latex2mathml"):
    datas += collect_data_files(math_package)
    datas += copy_metadata(math_package)

version_gui = os.environ.get("ASUNA_VERSION_INFO_GUI") or None
version_consola = os.environ.get("ASUNA_VERSION_INFO_CONSOLA") or None

_COMUNES = dict(
    pathex=[],
    binaries=[],
    datas=datas,
    hiddenimports=[],
    hookspath=[],
    runtime_hooks=[],
    excludes=["tkinter", "tests", "pytest"],
    noarchive=False,
)

a_gui = Analysis([str(SPEC_DIR / "lanzador_gui.py")], **_COMUNES)
a_consola = Analysis([str(SPEC_DIR / "lanzador_consola.py")], **_COMUNES)

pyz_gui = PYZ(a_gui.pure)
pyz_consola = PYZ(a_consola.pure)

exe_gui = EXE(
    pyz_gui,
    a_gui.scripts,
    [],
    exclude_binaries=True,
    name="ASUNA",
    icon=ICONO,
    version=version_gui,
    console=False,
    debug=False,
    strip=False,
    upx=False,
)

exe_consola = EXE(
    pyz_consola,
    a_consola.scripts,
    [],
    exclude_binaries=True,
    name="asuna-consola",
    icon=ICONO,
    version=version_consola,
    console=True,
    debug=False,
    strip=False,
    upx=False,
)

coll = COLLECT(
    exe_gui,
    exe_consola,
    a_gui.binaries,
    a_gui.datas,
    a_consola.binaries,
    a_consola.datas,
    strip=False,
    upx=False,
    name="ASUNA",
)
