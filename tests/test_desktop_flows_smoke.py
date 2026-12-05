"""Smokes REALES de flujos Desktop sobre el ejecutable congelado (C10.7):
recordatorio end-to-end, memoria, superficie Estado y proveedor offline.
Semi-manuales: el humano ejecuta el checklist en la GUI real y el smoke
valida evidencia SEGURA (conteos en la base desechable, códigos de salida);
jamás se descifra contenido. OPT-IN doble + onedir auditado (fail-closed).

    ASUNA_SMOKE_CONFIRM=1 ASUNA_SMOKE_EXE=<onedir> \
        pytest -s -m desktop_smoke tests/test_desktop_flows_smoke.py

Matriz completa: docs/desktop_smokes.md.
"""

from __future__ import annotations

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


def _sesion_con_checklist(
    tmp_path: Path,
    titulo: str,
    pasos: list[str],
    *,
    env_extra: dict[str, str] | None = None,
):  # noqa: ANN201
    """Lanza una sesión GUI desechable con checklist y espera el cierre
    humano. Devuelve (env, returncode)."""
    onedir = onedir_auditado()
    env = entorno_desechable(tmp_path)
    if env_extra:
        env.update(env_extra)
    datos = perfil_datos(env)
    proc = None
    try:
        checklist(titulo, [*pasos, CIERRE_REAL])
        proc = lanzar_gui(onedir, env)
        esperar(
            lambda: datos.is_dir() and any(datos.iterdir()),
            TIMEOUT_ARRANQUE,
            "boot real del flujo",
        )
        esperar(
            lambda: proc.poll() is not None,
            2 * TIMEOUT_HUMANO + TIMEOUT_CIERRE,
            "cierre de la sesión del flujo",
        )
        return env, proc.returncode
    finally:
        terminar_arbol(proc)


def test_recordatorio_end_to_end(tmp_path: Path) -> None:
    requiere_doble_candado()
    env, rc = _sesion_con_checklist(
        tmp_path,
        "recordatorio end-to-end (avisos por consola, jamás toast)",
        [
            "En Recordatorios crea «prueba smoke en 1 minuto» y CONFIRMA.",
            "Espera a que venza: el aviso sale por consola (backend console) "
            "y la tarjeta pasa por Hoy/estado entregado.",
            "Márcalo como completado.",
        ],
    )
    assert rc == 0
    db = perfil_datos(env) / "asuna.db"
    recordatorios = contar_filas(db, "reminders")
    eventos = contar_filas(db, "reminder_events")
    assert recordatorios > 0, "no se persistió el recordatorio"
    assert eventos > 0, "no hubo eventos de recordatorio (ciclo no ejercitado)"
    print(f"EVIDENCIA: reminders={recordatorios} reminder_events={eventos}")


def test_memoria_crear_consultar_corregir_olvidar(tmp_path: Path) -> None:
    requiere_doble_candado()
    # SIN proveedor real, sin gasto y sin red: el proveedor es `fake`
    # (explícito en el entorno desechable) y el ciclo completo usa las
    # FRASES DETERMINISTAS del núcleo (intents de memoria + confirmaciones
    # escritas), que no dependen del LLM.
    env, rc = _sesion_con_checklist(
        tmp_path,
        "memoria con frases deterministas del núcleo (proveedor fake)",
        [
            "En Conversación escribe EXACTAMENTE: «recuerda que mi color de "
            "prueba es azul» y CONFIRMA la propuesta escribiendo «sí».",
            "Escribe «¿qué recuerdas de mí?» y verifica el inventario seguro.",
            "Ve a Memoria, abre el recuerdo de prueba, corrígelo con el "
            "editor (p. ej. «mi color de prueba es verde») y confirma «sí».",
            "Olvídalo desde Memoria con la confirmación honesta.",
        ],
    )
    assert rc == 0
    db = perfil_datos(env) / "asuna.db"
    # La bitácora de OLVIDOS vive en memory_forget_audit (migración 0005).
    auditoria = contar_filas(db, "memory_forget_audit")
    assert auditoria > 0, "sin rastro de auditoría de memoria (ciclo incompleto)"
    print(
        "EVIDENCIA: memory_forget_audit="
        f"{auditoria} memories={contar_filas(db, 'memories')} (solo conteos, "
        "sin leer contenido)"
    )


def test_superficie_estado_y_actualizacion(tmp_path: Path) -> None:
    requiere_doble_candado()
    env, rc = _sesion_con_checklist(
        tmp_path,
        "superficie Estado",
        [
            "Abre Estado: verifica las cuatro tarjetas y el resumen sereno.",
            "Presiona «Actualizar estado» y verifica que el botón se "
            "deshabilita y vuelve, sin robar el foco.",
            "Abre el plegable técnico y verifica cifras sin secretos.",
        ],
    )
    assert rc == 0
    logs = Path(env["LOCALAPPDATA"]) / "ASUNA"
    assert logs.is_dir()
    print("EVIDENCIA: sesión de Estado cerrada con 0 sobre perfil desechable.")


def test_proveedor_offline_y_recuperacion_visual(tmp_path: Path) -> None:
    requiere_doble_candado()
    # El proveedor NO puede ser `fake` aquí (siempre "disponible"): se usa el
    # proveedor `local` contra un endpoint loopback CERRADO y controlado por
    # este smoke (socket ligado sin listen ⇒ rechazo determinista; no depende
    # de que Ollama esté apagado ni de un puerto al azar). El primer intento
    # de conversación provoca una CONEXIÓN FALLIDA REAL; la honestidad visual
    # (chip/brasa/banner) se verifica DESPUÉS de ese intento.
    from smoke_desktop_util import endpoint_loopback_cerrado

    with endpoint_loopback_cerrado() as puerto:
        env, rc = _sesion_con_checklist(
            tmp_path,
            "proveedor offline (conexión fallida real) y honestidad visual",
            [
                "Intenta conversar UNA vez: el proveedor local apunta a un "
                "endpoint cerrado y la conexión DEBE fallar de verdad.",
                "DESPUÉS del intento verifica: chip de proveedor no "
                "disponible, brasa HUECA y banner sereno de Hoy.",
                "Verifica que Recordatorios sigue funcionando (no depende "
                "del proveedor).",
            ],
            env_extra={
                "ASUNA_LLM__PROVIDER": "local",
                "ASUNA_LOCAL__BASE_URL": f"http://127.0.0.1:{puerto}",
            },
        )
    assert rc == 0
    db = perfil_datos(env) / "asuna.db"
    assert db.is_file(), "el modo offline debe seguir persistiendo localmente"
    print("EVIDENCIA: sesión offline cerrada con 0; base local presente.")
