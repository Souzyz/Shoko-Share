"""Integración de memoria en ConversationService: flujo explícito cero-LLM,
recuperación en contexto, post-guard de afirmaciones de guardado, paridad de
proveedores. Intención determinista y post-guard."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from asuna.core.memory.capability import MemoryCapability
from asuna.core.memory.intent import (
    MemoryIntentKind,
    classify_memory_intent,
    infer_class,
)
from asuna.core.memory.models import MemoryClass
from asuna.core.memory.retrieval import MemoryRetrievalService
from asuna.core.memory.service import MemoryService
from asuna.core.conversation import ConversationService
from asuna.core.scope_guard import ScopeGuard, ViolationType
from asuna.core.session import SessionService
from asuna.llm.gateway import LLMGateway
from asuna.llm.providers.fake import FakeProvider
from asuna.memory.store import WorkingMemoryService
from asuna.persona.loader import PersonaLoader
from asuna.security.crypto import FieldCrypto
from asuna.security.keyed_digest import KeyedDigest
from asuna.security.secrets import generate_master_key
from asuna.storage.db import Database
from asuna.storage.migrations_runner import apply_migrations
from asuna.storage.repos.context_cutoff import ContextCutoffRepo
from asuna.storage.repos.memories import MemoriesRepo
from asuna.storage.repos.memory_exclusions import MemoryExclusionsRepo
from asuna.storage.repos.memory_records import MemoryRecordsRepo
from asuna.storage.repos.memory_selections import MemorySelectionsRepo
from asuna.storage.repos.proposal_reservations import ProposalReservationsRepo
from asuna.storage.repos.session_state import SessionStateRepo

NOW = datetime(2026, 7, 22, 16, 0, 0, tzinfo=timezone.utc)
KEY = generate_master_key().encode("ascii")
TRAP = "SECRETO-CONV-MEM"

PERSONA_FILES = {
    "principios.md": "# Principios\nSoy ASUNA.",
    "comunicacion.md": "# Comunicación\nClara.",
    "preferencias.yaml": "idioma:\n  principal: es-MX\n",
    "limites.md": "# Límites\nNo invento.",
}


class Clock:
    def __init__(self, m: datetime) -> None:
        self.m = m

    def __call__(self) -> datetime:
        return self.m


async def make_service(tmp_path: Path, provider: FakeProvider):
    persona_dir = tmp_path / "persona"
    persona_dir.mkdir()
    for name, content in PERSONA_FILES.items():
        (persona_dir / name).write_text(content, encoding="utf-8")
    db = Database(tmp_path / "asuna.db")
    await apply_migrations(db)
    crypto = FieldCrypto(KEY)
    digest = KeyedDigest(KEY)
    clock = Clock(NOW)
    mem_service = MemoryService(
        MemoriesRepo(db), MemoryExclusionsRepo(db),
        ProposalReservationsRepo(db), crypto, digest,
        owner_id="max", selections=MemorySelectionsRepo(db), clock=clock,
    )
    service = ConversationService(
        persona_loader=PersonaLoader(persona_dir),
        session=SessionService(SessionStateRepo(db)),
        working_memory=WorkingMemoryService(MemoryRecordsRepo(db), ttl_hours=36),
        gateway=LLMGateway(provider),
        scope_guard=ScopeGuard(),
        memories=MemoryCapability(mem_service, "max"),
        memory_retrieval=MemoryRetrievalService(
            MemoriesRepo(db), crypto, digest,
        ),
        cutoff_repo=ContextCutoffRepo(db),
        owner_id="max",
    )
    return db, service, mem_service


class TestIntentClassification:
    def test_save_intent_and_subject(self) -> None:
        intent = classify_memory_intent("recuerda que Leo cumple el 16")
        assert intent.kind is MemoryIntentKind.SAVE
        assert intent.subject == "Leo cumple el 16"

    def test_reminder_is_not_memory_save(self) -> None:
        # "recuérdame X" es recordatorio (lo maneja el ScopeGuard), no save.
        assert classify_memory_intent("recuérdame llamar al dentista") is None

    def test_query_intent(self) -> None:
        assert classify_memory_intent("¿qué recuerdas de mí?").kind is (
            MemoryIntentKind.QUERY
        )

    def test_infer_class(self) -> None:
        assert infer_class("prefiero el café sin azúcar") is MemoryClass.PREFERENCE
        assert infer_class("mi hermano Leo cumple el 16") is MemoryClass.PERSON


class TestPostGuardSaveClaim:
    def test_false_save_claim_blocked(self) -> None:
        guard = ScopeGuard()
        verdict = guard.review("Listo, lo guardé en tu memoria permanente.")
        assert verdict.safe is False
        assert ViolationType.EXECUTION_CLAIM in verdict.violations

    def test_casual_recall_not_blocked(self) -> None:
        guard = ScopeGuard()
        assert guard.review("Ya lo recuerdo, me lo dijiste hace rato.").safe is True


class TestConversationalFlow:
    async def test_save_confirm_cero_llm(self, tmp_path: Path) -> None:
        provider = FakeProvider()
        db, service, mem = await make_service(tmp_path, provider)
        try:
            first = await service.handle(
                "s1", f"recuerda que {TRAP} es mi color favorito", now=NOW
            )
            assert first.provider == "core"
            assert first.llm_called is False
            assert "¿Quieres que lo recuerde?" in first.text
            second = await service.handle("s1", "sí", now=NOW)
            assert second.text == "Listo, ya lo recuerdo."
            assert len(second.memory_evidence) == 1
            assert second.memory_evidence[0].action_kind.value == "memory_saved"
            assert provider.call_count == 0  # cero llamadas en TODO el flujo
            # Existe de verdad y sin fugas.
            actives = await MemoriesRepo(db).list_active("max")
            assert len(actives) == 1
            for table in ("memories", "memory_terms"):
                for row in await db.fetch_all(f"SELECT * FROM {table}"):
                    for key in row.keys():
                        assert TRAP not in str(row[key])
        finally:
            await db.close()

    async def test_reject_creates_nothing(self, tmp_path: Path) -> None:
        provider = FakeProvider()
        db, service, mem = await make_service(tmp_path, provider)
        try:
            await service.handle("s1", "recuerda que me gusta el jazz", now=NOW)
            reply = await service.handle("s1", "no", now=NOW)
            assert "no lo guardo" in reply.text
            assert await MemoriesRepo(db).list_active("max") == []
            assert provider.call_count == 0
        finally:
            await db.close()

    async def test_query_inventory(self, tmp_path: Path) -> None:
        provider = FakeProvider()
        db, service, mem = await make_service(tmp_path, provider)
        try:
            await service.handle("s1", "recuerda que me gusta el jazz", now=NOW)
            await service.handle("s1", "sí", now=NOW)
            reply = await service.handle("s2", "¿qué recuerdas de mí?", now=NOW)
            assert reply.provider == "core"
            assert "por categoría" in reply.text
            assert provider.call_count == 0
        finally:
            await db.close()

    async def test_retrieval_injects_memory_into_prompt(
        self, tmp_path: Path
    ) -> None:
        provider = FakeProvider(capture_requests=True)
        db, service, mem = await make_service(tmp_path, provider)
        try:
            await service.handle("s1", "recuerda que me gusta el jazz", now=NOW)
            await service.handle("s1", "sí", now=NOW)
            # Un turno normal que menciona "jazz" recupera el recuerdo.
            await service.handle("s1", "ponme música de jazz porfa", now=NOW)
            assert provider.call_count == 1
            request = provider.captured_requests[-1]
            joined = "\n".join(m.content for m in request.messages)
            assert "jazz" in joined
            assert "[recuerdos]" in joined  # inyectado como dato de referencia
        finally:
            await db.close()

    async def test_no_effects_on_reminders(self, tmp_path: Path) -> None:
        provider = FakeProvider()
        db, service, mem = await make_service(tmp_path, provider)
        try:
            await service.handle("s1", "recuerda que corro los jueves", now=NOW)
            await service.handle("s1", "sí", now=NOW)
            # Guardar memoria NO crea recordatorios.
            assert await db.fetch_all("SELECT * FROM reminders") == []
        finally:
            await db.close()
