"""CL-4 (cerebro local): contadores del ensamblado de contexto.

`build_conversation_prompt_with_stats` devuelve byte a byte lo mismo que
`build_conversation_prompt` más un `ContextStats` sin contenido que hace
observable el truncado determinista, los presupuestos separados y las
invariantes (bloque estable primero, referencia no confiable antes del
historial, mensaje actual último, cero duplicados)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from asuna.config.settings import SessionSettings
from asuna.core.context_assembler import (
    REFERENCE_DATA_OPEN,
    ContextStats,
    build_conversation_prompt,
    build_conversation_prompt_with_stats,
)
from asuna.core.conversation import ConversationService
from asuna.core.session import SessionService, SessionSnapshot, SessionTurn
from asuna.llm.gateway import LLMGateway
from asuna.llm.providers.fake import FakeProvider
from asuna.memory.store import WorkingMemoryService
from asuna.persona.loader import PersonaLoader
from asuna.storage.db import Database
from asuna.storage.migrations_runner import apply_migrations
from asuna.storage.repos.memory_records import MemoryRecordRow
from asuna.storage.repos.memory_records import MemoryRecordsRepo
from asuna.storage.repos.session_state import SessionStateRepo

NOW = datetime(2026, 9, 8, 12, 0, 0, tzinfo=timezone.utc)
PERSONA = "# Persona sintetica\n\nSoy Shoko, persona sintetica de prueba."


def turnos(n: int, chars: int = 40) -> tuple[SessionTurn, ...]:
    out: list[SessionTurn] = []
    for i in range(n):
        at = NOW - timedelta(minutes=n - i)
        out.append(SessionTurn(role="user", content=f"u{i} " + "x" * chars, at=at))
        out.append(SessionTurn(role="assistant", content=f"a{i} " + "y" * chars, at=at))
    return tuple(out)


def snapshot(n: int, chars: int = 40, summary: str = "") -> SessionSnapshot:
    return SessionSnapshot(session_id="s", summary=summary, turns=turnos(n, chars), updated_at=NOW)


def registro(contenido: str, minutos: int = 0) -> MemoryRecordRow:
    return MemoryRecordRow(
        id=f"r-{minutos}", level="working", category="nota", content=contenido,
        source="conversation", created_at=NOW - timedelta(minutes=minutos),
        expires_at=NOW + timedelta(hours=1),
    )


def memoria(contenido: str, i: int) -> SimpleNamespace:
    return SimpleNamespace(content=contenido, memory_id=f"m{i}", memory_class=SimpleNamespace(value="preference"), date="2026-09-01")


def construir(**kw):  # noqa: ANN003, ANN201
    base = dict(
        persona_block=PERSONA, snapshot=snapshot(0), working_records=[],
        current_message="mensaje actual", max_total_chars=4000,
        max_session_chars=1500, max_working_chars=800, now=NOW,
    )
    base.update(kw)
    return build_conversation_prompt_with_stats(**base)


class TestByteAByte:
    @pytest.mark.parametrize("kw", [
        {},
        {"snapshot": snapshot(5)},
        {"snapshot": snapshot(30), "max_session_chars": 600},
        {"snapshot": snapshot(3, summary="resumen previo"), "working_records": [registro("nota uno"), registro("nota dos", 5)]},
        {"memories": [memoria("recuerdo largo " * 10, 1), memoria("otro", 2)], "max_memory_chars": 300},
    ])
    def test_identico_con_y_sin_stats(self, kw: dict) -> None:
        base = dict(
            persona_block=PERSONA, snapshot=snapshot(0), working_records=[],
            current_message="mensaje actual", max_total_chars=4000,
            max_session_chars=1500, max_working_chars=800, now=NOW,
        )
        base.update(kw)
        antiguo = build_conversation_prompt(**base)
        nuevo = build_conversation_prompt_with_stats(**base)
        assert antiguo == (nuevo[0], nuevo[1])
        assert isinstance(nuevo[2], ContextStats)


class TestContadores:
    def test_sin_historial(self) -> None:
        system, messages, s = construir()
        assert s.history_units_total == 0 and s.history_units_included == 0
        assert s.messages_n == 1 and s.reference_chars == 0 and s.reference_first is True
        assert s.system_chars == len(system) and s.current_message_chars == len("mensaje actual")
        assert s.total_chars == s.system_chars + s.current_message_chars
        assert s.remaining_chars == 4000 - s.total_chars and s.truncated is False
        assert s.duplicate_source_messages == 0 and s.messages_with_repeated_text == 0

    def test_truncado_determinista_por_unidades_completas(self) -> None:
        # 30 unidades de ~90 chars; presupuesto de sesión 600 ⇒ 6 unidades.
        _, messages, s = construir(snapshot=snapshot(30), max_session_chars=600)
        assert s.history_units_total == 30
        assert s.history_units_included == 6
        assert s.history_chars_included == 6 * (44 + 44)
        total_historial = sum(len(t.content) for t in turnos(30))
        assert s.history_chars_dropped == total_historial - s.history_chars_included
        assert s.truncated is True
        # Recencia: las incluidas son las 6 últimas, en orden cronológico.
        assert [m.content.split(" ")[0] for m in messages[:-1]] == [
            f"{r}{i}" for i in range(24, 30) for r in ("u", "a")
        ]
        assert messages[-1].content == "mensaje actual"

    def test_presupuestos_separados_y_resumen(self) -> None:
        _, messages, s = construir(
            snapshot=snapshot(3, summary="resumen previo"),
            working_records=[registro("nota uno"), registro("nota dos", 5)],
        )
        assert s.summary_present and s.summary_included
        assert s.working_records_total == 2 and s.working_records_included == 2
        assert s.reference_first is True and messages[0].content.startswith(REFERENCE_DATA_OPEN)
        assert s.messages_n == 1 + 6 + 1 and s.truncated is False
        assert s.budget_session_chars == 1500 and s.budget_working_chars == 800

    def test_memoria_de_trabajo_recortada_cuenta_como_truncado(self) -> None:
        _, _, s = construir(
            working_records=[registro("a" * 300), registro("b" * 300, 1), registro("c" * 300, 2)],
            max_working_chars=500,
        )
        assert s.working_records_total == 3
        assert 0 < s.working_records_included < 3
        assert s.truncated is True

    def test_recuerdos_recuperados_contados(self) -> None:
        _, _, s = construir(memories=[memoria("uno", 1), memoria("dos", 2), memoria("tres " * 100, 3)], max_memory_chars=260)
        assert s.memories_total == 3
        assert s.memories_included == 2
        assert s.truncated is True

    def test_resumen_que_no_cabe_se_omite_y_marca_truncado(self) -> None:
        _, _, s = construir(snapshot=snapshot(10, chars=60, summary="R" * 500), max_session_chars=1300)
        assert s.summary_present is True
        assert s.summary_included is False
        assert s.truncated is True

    def test_sin_duplicados_y_dentro_del_presupuesto(self) -> None:
        _, _, s = construir(snapshot=snapshot(12, summary="resumen"), working_records=[registro("nota")])
        assert s.duplicate_source_messages == 0 and s.messages_with_repeated_text == 0
        assert s.total_chars <= s.budget_total_chars and s.remaining_chars >= 0

    @pytest.mark.parametrize("libres, llega", [(4000, "hora y semana"), (200, "hora"), (40, "")])
    def test_la_hora_va_antes_que_la_semana_si_no_caben(self, libres: int, llega: str) -> None:
        usados = construir(max_total_chars=9000)[2].total_chars
        hora, semana = "Ahora es viernes.", "Física. " * 40 + REFERENCE_DATA_OPEN
        _, messages, s = construir(max_total_chars=usados + libres, phone_reference=(hora, semana))
        dicho = messages[0].content if len(messages) == 2 else ""
        assert (hora in dicho, "Física" in dicho) == ("hora" in llega, "semana" in llega)
        assert s.phone_reference_chars == len(dicho) and s.truncated is ("semana" not in llega)
        assert dicho.count(REFERENCE_DATA_OPEN) == bool(llega), "lo que escribieron otros no se sale de los datos"
        assert messages[-1].content == "mensaje actual"

    def test_stats_solo_enteros_y_booleanos(self) -> None:
        _, _, s = construir(snapshot=snapshot(2, summary="resumen secreto"), working_records=[registro("nota secreta")])
        volcado = s.model_dump()
        assert all(isinstance(v, (int, bool)) for v in volcado.values())
        assert "secret" not in repr(s)


PERSONA_FILES = {
    "principios.md": "# Principios\nSoy Shoko, persona sintetica.",
    "comunicacion.md": "# Comunicacion\nBreve.",
    "preferencias.yaml": "idioma:\n  principal: es-MX\n",
    "limites.md": "# Limites\nNo invento hechos.",
}


class TestReplyTransportaStats:
    async def test_reply_normal_lleva_stats_y_ruta_local_no(self, tmp_path: Path) -> None:
        persona_dir = tmp_path / "persona"
        persona_dir.mkdir()
        for nombre, contenido in PERSONA_FILES.items():
            (persona_dir / nombre).write_text(contenido, encoding="utf-8")
        db = Database(tmp_path / "asuna.db")
        await apply_migrations(db)
        try:
            proveedor = FakeProvider(capture_requests=True)
            sesion = SessionService(SessionStateRepo(db), session=SessionSettings())
            servicio = ConversationService(
                persona_loader=PersonaLoader(persona_dir),
                session=sesion,
                working_memory=WorkingMemoryService(MemoryRecordsRepo(db), ttl_hours=36),
                gateway=LLMGateway(proveedor),
            )
            for i in range(3):
                await sesion.append_exchange("s1", f"pregunta {i}", f"respuesta {i}", at=NOW - timedelta(minutes=10 - i))
            reply = await servicio.handle("s1", "seguimos", now=NOW)
            assert reply.context_stats is not None
            s = reply.context_stats
            assert s.history_units_total == 3 and s.history_units_included == 3
            assert s.messages_n == len(proveedor.captured_requests[0].messages)
            assert s.system_chars == len(proveedor.captured_requests[0].system)
            assert s.truncated is False and s.duplicate_source_messages == 0 and s.messages_with_repeated_text == 0
            # Ruta local del ScopeGuard: sin proveedor, sin ensamblado.
            local = await servicio.handle("s1", "hazme un script en python que ordene archivos", now=NOW + timedelta(minutes=1))
            assert local.llm_called is False and local.context_stats is None
        finally:
            await db.close()
