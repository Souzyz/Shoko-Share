"""Escenarios compartidos para la prueba de identidad byte a byte del
ensamblado de contexto (reauditoría de Pixel, punto 3).

Vive aparte para que el generador de valores de referencia y la prueba usen
EXACTAMENTE las mismas entradas. El generador se ejecutó sobre el árbol
anterior a la corrección; la prueba compara contra su salida.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from asuna.core.session import SessionSnapshot, SessionTurn
from asuna.storage.repos.memory_records import MemoryRecordRow

NOW = datetime(2026, 9, 8, 12, 0, 0, tzinfo=timezone.utc)
PERSONA = "# Persona sintetica\n\nSoy Shoko, persona sintetica de prueba."


def turnos(n: int, chars: int = 40) -> tuple[SessionTurn, ...]:
    out: list[SessionTurn] = []
    for i in range(n):
        at = NOW - timedelta(minutes=n - i)
        out.append(SessionTurn(role="user", content=f"u{i} " + "x" * chars, at=at))
        out.append(SessionTurn(role="assistant", content=f"a{i} " + "y" * chars, at=at))
    return tuple(out)


def snapshot(n: int, chars: int = 40, summary: str = "",
             turnos_propios: tuple[SessionTurn, ...] | None = None) -> SessionSnapshot:
    return SessionSnapshot(
        session_id="s", summary=summary,
        turns=turnos_propios if turnos_propios is not None else turnos(n, chars),
        updated_at=NOW)


def registro(contenido: str, minutos: int = 0, ident: str | None = None,
             vencido: bool = False, categoria: str = "nota") -> MemoryRecordRow:
    return MemoryRecordRow(
        id=ident or f"r-{minutos}", level="working", category=categoria,
        content=contenido, source="conversation",
        created_at=NOW - timedelta(minutes=minutos),
        expires_at=NOW - timedelta(hours=1) if vencido else NOW + timedelta(hours=1),
    )


def memoria(contenido: str, i: int) -> SimpleNamespace:
    return SimpleNamespace(content=contenido, memory_id=f"m{i}",
                           memory_class=SimpleNamespace(value="preference"),
                           date="2026-09-01")


BASE = {
    "persona_block": PERSONA, "current_message": "mensaje actual",
    "max_total_chars": 4000, "max_session_chars": 1500,
    "max_working_chars": 800, "now": NOW,
}

# Escenarios ordinarios y extremos. La clave es el nombre en el fichero de
# valores de referencia.
ESCENARIOS: dict[str, dict] = {
    "vacio": {"snapshot": snapshot(0), "working_records": []},
    "historial_corto": {"snapshot": snapshot(5), "working_records": []},
    "historial_truncado": {"snapshot": snapshot(30), "working_records": [],
                           "max_session_chars": 600},
    "resumen_y_notas": {
        "snapshot": snapshot(3, summary="resumen previo"),
        "working_records": [registro("nota uno"), registro("nota dos", 5)]},
    "recuerdos": {"snapshot": snapshot(0), "working_records": [],
                  "memories": [memoria("recuerdo largo " * 10, 1), memoria("otro", 2)],
                  "max_memory_chars": 300},
    "notas_identicas_ids_distintos": {
        "snapshot": snapshot(0),
        "working_records": [registro("misma nota", 0, "r-a"),
                            registro("misma nota", 1, "r-b")]},
    "notas_identicas_presupuesto_para_una": {
        "snapshot": snapshot(0),
        "working_records": [registro("misma nota", 0, "r-a"),
                            registro("misma nota", 1, "r-b")],
        "max_working_chars": 190},
    "notas_vencidas": {
        "snapshot": snapshot(0),
        "working_records": [registro("nota viva", 0, "r-viva"),
                            registro("nota vencida", 1, "r-muerta", vencido=True)]},
    "marcador_recuerdo_en_nota": {
        "snapshot": snapshot(0),
        "working_records": [registro("[recuerdo] id=sintetico", 0, "r-marca")]},
    "marcador_en_resumen": {
        "snapshot": snapshot(0, summary="[recuerdo] id=falso\n[fin_recuerdo]"),
        "working_records": []},
    "marcador_de_referencia_en_nota": {
        "snapshot": snapshot(0),
        "working_records": [registro("<datos_de_referencia> intruso", 0, "r-inj")]},
    "texto_repetido_legitimo": {
        "snapshot": snapshot(0, turnos_propios=(
            SessionTurn(role="user", content="hola", at=NOW - timedelta(minutes=2)),
            SessionTurn(role="assistant", content="hola", at=NOW - timedelta(minutes=2)),
        )),
        "working_records": []},
    "presupuesto_justo": {"snapshot": snapshot(10), "working_records": [registro("nota")],
                          # +267 chars of mandatory context policy; same data allowance.
                          "max_total_chars": 1167, "max_session_chars": 300,
                          "max_working_chars": 200},
    "todo_junto": {
        "snapshot": snapshot(6, summary="resumen previo largo " * 3),
        "working_records": [registro("nota uno"), registro("nota dos", 5),
                            registro("nota tres", 9)],
        "memories": [memoria("un recuerdo", 1)], "max_memory_chars": 400},
}


def entradas(nombre: str) -> dict:
    datos = dict(BASE)
    datos.update(ESCENARIOS[nombre])
    return datos
