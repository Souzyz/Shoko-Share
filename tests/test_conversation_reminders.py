"""Integración de ReminderCapability en ConversationService: crear y
ejecutar recordatorios básicos JAMÁS llama a OpenAI ni a Qwen (decisión
20). El FakeProvider cuenta llamadas para demostrarlo."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from asuna.core.conversation import ConversationService
from asuna.core.reminders.capability import ReminderCapability
from asuna.core.reminders.service import ReminderService
from asuna.core.scope_guard import ScopeCategory, ScopeGuard
from asuna.core.session import SessionService
from asuna.llm.gateway import LLMGateway
from asuna.llm.providers.fake import FakeProvider
from asuna.memory.store import WorkingMemoryService
from asuna.persona.loader import PersonaLoader
from asuna.security.crypto import FieldCrypto
from asuna.security.secrets import generate_master_key
from asuna.storage.db import Database
from asuna.storage.migrations_runner import apply_migrations
from asuna.storage.repos.memory_records import MemoryRecordsRepo
from asuna.storage.repos.pending_actions import PendingActionsRepo
from asuna.storage.repos.reminders import RemindersRepo
from asuna.storage.repos.session_state import SessionStateRepo

# Miércoles 22 de julio de 2026, 10:00 CDMX.
START = datetime(2026, 7, 22, 16, 0, 0, tzinfo=timezone.utc)
TRAP = "SECRETO-TRAMPA-CONV"

PERSONA_FILES = {
    "principios.md": "# Principios\nSoy ASUNA.",
    "comunicacion.md": "# Comunicación\nClara.",
    "preferencias.yaml": "idioma:\n  principal: es-MX\n",
    "limites.md": "# Límites\nNo invento hechos.",
}


class Clock:
    def __init__(self, moment: datetime) -> None:
        self.moment = moment

    def __call__(self) -> datetime:
        return self.moment

    def advance(self, **kwargs: int) -> None:
        self.moment = self.moment + timedelta(**kwargs)


class Harness:
    def __init__(self) -> None:
        self.db: Database
        self.provider: FakeProvider
        self.service: ConversationService
        self.clock: Clock
        self.reminders: RemindersRepo


async def make_harness(tmp_path: Path, with_capability: bool = True) -> Harness:
    h = Harness()
    persona_dir = tmp_path / "persona"
    persona_dir.mkdir()
    for name, content in PERSONA_FILES.items():
        (persona_dir / name).write_text(content, encoding="utf-8")
    h.db = Database(tmp_path / "asuna.db")
    await apply_migrations(h.db)
    h.provider = FakeProvider()
    h.clock = Clock(START)
    h.reminders = RemindersRepo(h.db)
    guard = ScopeGuard()
    capability = None
    if with_capability:
        crypto = FieldCrypto(generate_master_key().encode("ascii"))
        reminder_service = ReminderService(
            h.reminders,
            PendingActionsRepo(h.db),
            crypto,
            timezone_name="America/Mexico_City",
            ttl_minutes=10,
            clock=h.clock,
        )
        capability = ReminderCapability(
            reminder_service,
            is_reminder_intent=lambda text: (
                guard.classify(text).category
                is ScopeCategory.REMINDER_INTENT
            ),
        )
    h.service = ConversationService(
        persona_loader=PersonaLoader(persona_dir),
        session=SessionService(SessionStateRepo(h.db)),
        working_memory=WorkingMemoryService(
            MemoryRecordsRepo(h.db), ttl_hours=36
        ),
        gateway=LLMGateway(h.provider),
        scope_guard=guard,
        reminders=capability,
    )
    return h


class TestConversationalFlow:
    async def test_full_flow_without_any_llm_call(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        h = await make_harness(tmp_path)
        try:
            with caplog.at_level(logging.DEBUG):
                first = await h.service.handle(
                    "s1", f"Recuérdame {TRAP} mañana", now=h.clock()
                )
                assert first.text == "¿A qué hora te aviso?"
                assert first.provider == "core"
                assert first.llm_called is False
                assert first.scope_category is ScopeCategory.REMINDER_INTENT
                assert first.tool_evidence == ()

                second = await h.service.handle(
                    "s1", "a las 8", now=h.clock()
                )
                assert second.text == "¿De la mañana o de la noche?"

                third = await h.service.handle(
                    "s1", "de la mañana", now=h.clock()
                )
                assert "¿Confirmas?" in third.text
                assert f"«{TRAP}»" in third.text
                assert "America/Mexico_City" in third.text

                fourth = await h.service.handle("s1", "sí", now=h.clock())
                assert "creé el recordatorio" in fourth.text
                assert len(fourth.tool_evidence) == 1
                evidence = fourth.tool_evidence[0]
                assert evidence.action_kind.value == "reminder_created"
                assert evidence.status == "ok"

            # Cero llamadas al proveedor en TODO el flujo (decisión 20).
            assert h.provider.call_count == 0
            # El recordatorio existe de verdad (fuente: núcleo).
            stored = await h.reminders.get(evidence.action_id)
            assert stored is not None and stored.status == "scheduled"
            # Privacidad: sin contenido en logs ni en SQLite plano.
            assert TRAP not in caplog.text
            for table in ("reminders", "pending_actions", "reminder_events"):
                for row in await h.db.fetch_all(f"SELECT * FROM {table}"):
                    for key in row.keys():
                        assert TRAP not in str(row[key])
        finally:
            await h.db.close()

    async def test_reject_creates_nothing(self, tmp_path: Path) -> None:
        h = await make_harness(tmp_path)
        try:
            await h.service.handle(
                "s1", "recuérdame pagar la luz mañana a las 9 am",
                now=h.clock(),
            )
            reply = await h.service.handle("s1", "no", now=h.clock())
            assert "descarté la propuesta" in reply.text
            assert await h.reminders.list_by_status(("scheduled",)) == []
            assert h.provider.call_count == 0
        finally:
            await h.db.close()

    async def test_new_intent_while_pending_asks_explicitly(
        self, tmp_path: Path
    ) -> None:
        h = await make_harness(tmp_path)
        try:
            await h.service.handle(
                "s1", "recuérdame pagar la luz mañana a las 9 am",
                now=h.clock(),
            )
            reply = await h.service.handle(
                "s1", "recuérdame otra cosa el viernes a las 2 pm",
                now=h.clock(),
            )
            # No sustituye en silencio (decisión 6): pide palabras exactas.
            assert "Ya hay una propuesta de recordatorio pendiente" in reply.text
            assert "«confirma»" in reply.text and "«cancela»" in reply.text
            confirmed = await h.service.handle(
                "s1", "confirma", now=h.clock()
            )
            assert "pagar la luz" in confirmed.text  # la ORIGINAL
        finally:
            await h.db.close()

    async def test_junk_while_awaiting_data_reasks(
        self, tmp_path: Path
    ) -> None:
        h = await make_harness(tmp_path)
        try:
            await h.service.handle(
                "s1", "recuérdame estirar mañana", now=h.clock()
            )
            reply = await h.service.handle(
                "s1", "jajaja qué bonito día", now=h.clock()
            )
            assert reply.text == "¿A qué hora te aviso?"
            assert h.provider.call_count == 0
        finally:
            await h.db.close()

    async def test_expired_proposal_never_revives(
        self, tmp_path: Path
    ) -> None:
        h = await make_harness(tmp_path)
        try:
            await h.service.handle(
                "s1", "recuérdame meditar mañana a las 7 am", now=h.clock()
            )
            h.clock.advance(minutes=11)
            reply = await h.service.handle("s1", "sí", now=h.clock())
            # Sin propuesta vigente, "sí" es charla normal: va al proveedor.
            assert reply.llm_called is True
            assert h.provider.call_count == 1
            assert await h.reminders.list_by_status(("scheduled",)) == []
        finally:
            await h.db.close()

    async def test_without_capability_template_is_preserved(
        self, tmp_path: Path
    ) -> None:
        from asuna.core.scope_templates import TEMPLATES

        h = await make_harness(tmp_path, with_capability=False)
        try:
            reply = await h.service.handle(
                "s1", "Recuérdame llamar al dentista mañana", now=h.clock()
            )
            assert "no quedó guardado ni agendado" in reply.text
            assert reply.text != TEMPLATES["work_deliverable"]
            assert h.provider.call_count == 0
        finally:
            await h.db.close()

    async def test_sessions_are_independent(self, tmp_path: Path) -> None:
        h = await make_harness(tmp_path)
        try:
            await h.service.handle(
                "s1", "recuérdame A mañana a las 9 am", now=h.clock()
            )
            other = await h.service.handle(
                "s2", "recuérdame B mañana a las 3 pm", now=h.clock()
            )
            assert "¿Confirmas?" in other.text  # s2 propone sin conflicto
            confirmed = await h.service.handle("s2", "sí", now=h.clock())
            assert len(confirmed.tool_evidence) == 1
        finally:
            await h.db.close()
