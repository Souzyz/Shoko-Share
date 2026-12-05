"""Smokes REALES del ejecutable congelado (C10.7): arranque/cierre, reinicio
con recuperación, segunda instancia, bandeja y fin de sesión. OPT-IN doble:
marker `desktop_smoke` + `ASUNA_SMOKE_CONFIRM=1`; el onedir AUDITADO llega
por `ASUNA_SMOKE_EXE` y se valida contra su manifiesto (fail-closed).

Ejecución manual (humano presente; usar -s para ver los checklists):

    ASUNA_SMOKE_CONFIRM=1 ASUNA_SMOKE_EXE=<onedir> \
        pytest -s -m desktop_smoke tests/test_desktop_exe_smoke.py

Todo corre sobre un perfil DESECHABLE; jamás sobre los datos del usuario. Matriz
completa (plataforma, efectos, autorización, evidencia): docs/desktop_smokes.md.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from smoke_desktop_util import (
    CIERRE_REAL,
    TIMEOUT_ARRANQUE,
    TIMEOUT_CIERRE,
    TIMEOUT_HUMANO,
    checklist,
    contar_filas,
    entorno_desechable,
    esperar,
    lanzar_gui,
    onedir_auditado,
    perfil_datos,
    requiere_doble_candado,
    terminar_arbol,
)

pytestmark = pytest.mark.desktop_smoke


def test_arranque_real_y_cierre_coordinado(tmp_path: Path) -> None:
    requiere_doble_candado()
    onedir = onedir_auditado()
    env = entorno_desechable(tmp_path)
    datos = perfil_datos(env)
    proc = None
    try:
        checklist(
            "arranque y cierre coordinado",
            [
                "Espera la ventana Brasa (Gate NO debe aparecer: la clave "
                "desechable viaja por el entorno).",
                "Verifica riel, Hoy y el icono de Shoko en la barra de tareas.",
                f"{CIERRE_REAL} Hazlo antes de "
                f"{TIMEOUT_HUMANO + TIMEOUT_CIERRE:.0f}s.",
            ],
        )
        proc = lanzar_gui(onedir, env)
        esperar(
            lambda: datos.is_dir() and any(datos.iterdir()),
            TIMEOUT_ARRANQUE,
            "creación del perfil desechable (boot real)",
        )
        esperar(
            lambda: proc.poll() is not None,
            TIMEOUT_HUMANO + TIMEOUT_CIERRE,
            "cierre coordinado desde la bandeja",
        )
        assert proc.returncode == 0, "el cierre coordinado no salió con 0"
        assert (datos / "asuna.db").is_file(), "sin base en el perfil desechable"
    finally:
        terminar_arbol(proc)


def test_reinicio_y_recuperacion_persistida(tmp_path: Path) -> None:
    requiere_doble_candado()
    onedir = onedir_auditado()
    env = entorno_desechable(tmp_path)
    db = perfil_datos(env) / "asuna.db"
    proc = None
    try:
        checklist(
            "reinicio y recuperación persistida — PRIMERA sesión",
            [
                "Crea y CONFIRMA un recordatorio de prueba (p. ej. «prueba "
                "smoke mañana 9:00»).",
                CIERRE_REAL,
            ],
        )
        proc = lanzar_gui(onedir, env)
        esperar(lambda: db.is_file(), TIMEOUT_ARRANQUE, "boot real")
        esperar(
            lambda: proc.poll() is not None,
            TIMEOUT_HUMANO + TIMEOUT_CIERRE,
            "cierre de la primera sesión",
        )
        assert proc.returncode == 0
        antes = contar_filas(db, "reminders")
        assert antes > 0, "la primera sesión no persistió el recordatorio"

        checklist(
            "reinicio y recuperación persistida — SEGUNDA sesión",
            [
                "Verifica que el recordatorio creado sigue visible en "
                "Recordatorios.",
                CIERRE_REAL,
            ],
        )
        proc = lanzar_gui(onedir, env)
        esperar(
            lambda: proc.poll() is not None,
            TIMEOUT_HUMANO + TIMEOUT_CIERRE,
            "cierre de la segunda sesión",
        )
        assert proc.returncode == 0
        despues = contar_filas(db, "reminders")
        assert despues >= antes, "el reinicio perdió filas persistidas"
        print(f"EVIDENCIA: reminders antes={antes} después={despues}")
    finally:
        terminar_arbol(proc)


def test_segunda_instancia_mutex(tmp_path: Path) -> None:
    requiere_doble_candado()
    onedir = onedir_auditado()
    env = entorno_desechable(tmp_path)
    primera = None
    segunda = None
    try:
        checklist(
            "segunda instancia / mutex",
            [
                "Se abrirá una segunda instancia: verás el aviso «Shoko ya "
                "está abierta»; ciérralo con OK.",
                f"Después cierra la primera instancia. {CIERRE_REAL}",
            ],
        )
        primera = lanzar_gui(onedir, env)
        datos = perfil_datos(env)
        esperar(
            lambda: datos.is_dir() and any(datos.iterdir()),
            TIMEOUT_ARRANQUE,
            "boot de la primera instancia",
        )
        segunda = lanzar_gui(onedir, env)
        esperar(
            lambda: segunda.poll() is not None,
            TIMEOUT_HUMANO,
            "salida de la segunda instancia (cierra el aviso)",
        )
        assert segunda.returncode == 0, "la segunda instancia no salió con 0"
        assert primera.poll() is None, "la primera instancia murió"
        # El perfil no debe tener rastros DUPLICADOS de arranque: la segunda
        # instancia jamás llega a logs/data/Persona (contrato C10.4/MC1).
        esperar(
            lambda: primera.poll() is not None,
            TIMEOUT_HUMANO + TIMEOUT_CIERRE,
            "cierre de la primera instancia",
        )
        assert primera.returncode == 0
    finally:
        terminar_arbol(segunda)
        terminar_arbol(primera)


def test_bandeja_cierre_y_minimizacion(tmp_path: Path) -> None:
    requiere_doble_candado()
    onedir = onedir_auditado()
    env = entorno_desechable(tmp_path)
    proc = None
    try:
        checklist(
            "bandeja: ✕ minimiza, la bandeja cierra",
            [
                "Cuando la ventana esté lista, presiona ✕: la ventana debe "
                "OCULTARSE a la bandeja (el proceso sigue vivo) y la PRIMERA "
                "vez Shoko muestra el aviso «Sigo aquí en la bandeja…».",
                f"Espera el aviso de este smoke (~{TIMEOUT_HUMANO / 2:.0f}s). "
                f"Luego: {CIERRE_REAL}",
            ],
        )
        proc = lanzar_gui(onedir, env)
        datos = perfil_datos(env)
        esperar(
            lambda: datos.is_dir() and any(datos.iterdir()),
            TIMEOUT_ARRANQUE,
            "boot real",
        )
        # Ventana de tiempo para el paso ✕: el proceso debe SEGUIR vivo.
        time.sleep(min(TIMEOUT_HUMANO / 2, 150))
        assert proc.poll() is None, (
            "el proceso terminó tras ✕: debía minimizar a la bandeja"
        )
        print("EVIDENCIA: proceso vivo tras ✕ (minimizado a bandeja).")
        esperar(
            lambda: proc.poll() is not None,
            TIMEOUT_HUMANO + TIMEOUT_CIERRE,
            "cierre desde la bandeja",
        )
        assert proc.returncode == 0
    finally:
        terminar_arbol(proc)


def test_fin_de_sesion_commit_data(tmp_path: Path) -> None:
    requiere_doble_candado()
    # HONESTIDAD: cerrar la sesión REAL de Windows también mata al runner de
    # pytest, así que este flujo no puede instrumentarse de forma segura y
    # verificable desde aquí. El coordinador (SessionEndCoordinator +
    # commitDataRequest) está cubierto por pruebas unitarias; el procedimiento
    # MANUAL con logout real está documentado en docs/desktop_smokes.md.
    pytest.skip(
        "fin de sesión real no instrumentable con seguridad desde pytest; "
        "procedimiento manual en docs/desktop_smokes.md"
    )
