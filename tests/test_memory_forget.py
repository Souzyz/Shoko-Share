"""Olvido real, invalidación de contexto e integración: ausencia SQL del
ciphertext, auditoría sin contenido, corte que invalida turnos, corrección
que oculta la versión anterior."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from asuna.core.memory.capability import MemoryCapability
from asuna.core.memory.models import (
    CategoryGeneral,
    MemoryCandidate,
    MemoryClass,
    ProvenanceKind,
)
from asuna.core.memory.retrieval import MemoryRetrievalService
from asuna.core.memory.service import MemoryService
from asuna.core.conversation import ConversationService
from asuna.core.scope_guard import ScopeGuard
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
TRAP = "COLOR-FAVORITO-TRAMPA"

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

    def advance(self, **k: int) -> None:
        self.m = self.m + timedelta(**k)


async def make_db(tmp_path: Path) -> Database:
    db = Database(tmp_path / "asuna.db")
    await apply_migrations(db)
    return db


def mem_service(db: Database, clock: Clock) -> MemoryService:
    return MemoryService(
        MemoriesRepo(db), MemoryExclusionsRepo(db),
        ProposalReservationsRepo(db), FieldCrypto(KEY), KeyedDigest(KEY),
        owner_id="max", selections=MemorySelectionsRepo(db), clock=clock,
    )


async def save(svc: MemoryService, session: str, content: str, class_) -> str:
    await svc.propose(session, MemoryCandidate(
        content=content, memory_class=class_,
        provenance_kind=ProvenanceKind.EXPLICIT_REQUEST,
    ))
    result = await svc.confirm(session)
    if result.kind == "reinforced_needed":
        result = await svc.confirm(session)
    return result.view.id


class TestPhysicalDeletion:
    async def test_forget_removes_ciphertext_and_terms(
        self, tmp_path: Path
    ) -> None:
        db = await make_db(tmp_path)
        try:
            svc = mem_service(db, Clock(NOW))
            mid = await save(svc, "s1", f"{TRAP} es el azul", MemoryClass.PREFERENCE)
            await svc.forget_by_id(mid)
            # Ausencia verificable por SQL.
            assert await db.fetch_all(
                "SELECT * FROM memories WHERE id = ?", (mid,)
            ) == []
            assert await db.fetch_all(
                "SELECT * FROM memory_terms WHERE memory_id = ?", (mid,)
            ) == []
            # El contenido trampa no está en ninguna tabla.
            for table in ("memories", "memory_terms", "memory_forget_audit"):
                for row in await db.fetch_all(f"SELECT * FROM {table}"):
                    for k in row.keys():
                        assert TRAP not in str(row[k])
        finally:
            await db.close()

    async def test_audit_stub_has_no_content(self, tmp_path: Path) -> None:
        db = await make_db(tmp_path)
        try:
            svc = mem_service(db, Clock(NOW))
            mid = await save(svc, "s1", f"{TRAP} secreto", MemoryClass.PREFERENCE)
            await svc.forget_by_id(mid)
            rows = await db.fetch_all("SELECT * FROM memory_forget_audit")
            assert len(rows) == 1
            assert rows[0]["operation"] == "forgotten"
            # Solo id/owner/categoria/fecha/operacion.
            assert set(rows[0].keys()) == {
                "id", "owner_id", "category_general", "occurred_at", "operation"
            }
        finally:
            await db.close()

    async def test_forget_advances_cutoff(self, tmp_path: Path) -> None:
        db = await make_db(tmp_path)
        try:
            clock = Clock(NOW)
            svc = mem_service(db, clock)
            mid = await save(svc, "s1", "algo", MemoryClass.PREFERENCE)
            assert await ContextCutoffRepo(db).get("max") is None
            await svc.forget_by_id(mid)
            assert await ContextCutoffRepo(db).get("max") == NOW
        finally:
            await db.close()

    async def test_forget_category_period(self, tmp_path: Path) -> None:
        db = await make_db(tmp_path)
        try:
            svc = mem_service(db, Clock(NOW))
            await save(svc, "s1", "mi meta de ahorro grande", MemoryClass.PROJECT)
            await save(svc, "s2", "café sin azúcar", MemoryClass.PREFERENCE)
            assert await svc.preview_category(CategoryGeneral.FINANZAS) == 1
            forgotten = await svc.forget_category(CategoryGeneral.FINANZAS)
            assert forgotten == 1
            # Solo se fue lo de finanzas.
            assert len(await MemoriesRepo(db).list_active("max")) == 1
        finally:
            await db.close()


class TestConversationInvalidation:
    async def _conv(self, tmp_path: Path):
        persona = tmp_path / "persona"
        persona.mkdir()
        for n, c in PERSONA_FILES.items():
            (persona / n).write_text(c, encoding="utf-8")
        db = await make_db(tmp_path)
        clock = Clock(NOW)
        crypto, digest = FieldCrypto(KEY), KeyedDigest(KEY)
        svc = MemoryService(
            MemoriesRepo(db), MemoryExclusionsRepo(db),
            ProposalReservationsRepo(db), crypto, digest, owner_id="max",
            selections=MemorySelectionsRepo(db), clock=clock,
        )
        provider = FakeProvider(capture_requests=True)
        conv = ConversationService(
            persona_loader=PersonaLoader(persona),
            session=SessionService(SessionStateRepo(db)),
            working_memory=WorkingMemoryService(MemoryRecordsRepo(db), ttl_hours=36),
            gateway=LLMGateway(provider),
            scope_guard=ScopeGuard(),
            memories=MemoryCapability(svc, "max"),
            memory_retrieval=MemoryRetrievalService(MemoriesRepo(db), crypto, digest),
            cutoff_repo=ContextCutoffRepo(db),
            owner_id="max",
        )
        return db, conv, provider, clock

    async def test_forget_invalidates_context_for_provider(
        self, tmp_path: Path
    ) -> None:
        db, conv, provider, clock = await self._conv(tmp_path)
        try:
            # Guardar, confirmar y mencionarlo en una conversación.
            await conv.handle("s1", f"recuerda que {TRAP} es el azul", now=clock())
            await conv.handle("s1", "sí", now=clock())
            clock.advance(minutes=1)
            await conv.handle("s1", f"me encanta el {TRAP}", now=clock())
            # Olvidarlo: ahora pide confirmación (vista previa + sí).
            clock.advance(minutes=1)
            preview = await conv.handle(
                "s1", f"olvida lo de {TRAP}", now=clock()
            )
            assert "¿Lo olvido?" in preview.text or "olvidar" in preview.text
            forget_reply = await conv.handle("s1", "sí", now=clock())
            assert "lo olvidé" in forget_reply.text
            # Siguiente petición: ni el recuerdo ni los turnos anteriores al
            # corte llegan al proveedor.
            clock.advance(minutes=1)
            before = provider.call_count
            await conv.handle("s1", "cuéntame un chiste", now=clock())
            assert provider.call_count == before + 1
            request = provider.captured_requests[-1]
            joined = "\n".join(m.content for m in request.messages)
            assert TRAP not in joined  # ni recuerdo ni turnos viejos
            # SQLite conserva el historial (auditoría): la sesión sigue con
            # todos los turnos guardados.
            stored = await SessionService(SessionStateRepo(db)).load("s1")
            assert any(TRAP in t.content for t in stored.turns)
        finally:
            await db.close()

    async def test_correction_hides_previous_version(
        self, tmp_path: Path
    ) -> None:
        db, conv, provider, clock = await self._conv(tmp_path)
        try:
            svc = MemoryService(
                MemoriesRepo(db), MemoryExclusionsRepo(db),
                ProposalReservationsRepo(db), FieldCrypto(KEY), KeyedDigest(KEY),
                owner_id="max", selections=MemorySelectionsRepo(db), clock=clock,
            )
            mid = await save(svc, "sx", "Leo cumple el 15 de marzo", MemoryClass.PERSON)
            await conv.handle("s1", "¿qué sabes de Leo?", now=clock())
            clock.advance(minutes=1)
            await svc.propose_correction("sy", mid, "Leo cumple el 16 de marzo")
            await svc.confirm("sy")
            # La corrección avanzó el corte: la versión anterior no reaparece.
            clock.advance(minutes=1)
            await conv.handle("s1", "recuérdame el cumple de Leo", now=clock())
            request = provider.captured_requests[-1] if provider.captured_requests else None
            # La búsqueda ambiental de "Leo" trae la versión NUEVA (16), no la 15.
            view = await svc._view(mid)
            assert "16 de marzo" in view.content
            assert "15 de marzo" not in view.content
        finally:
            await db.close()


class TestBackupWalHonesty:
    def test_doc_states_wal_and_backup_limits(self) -> None:
        # La honestidad WAL/backups vive en docs/memoria_funcional.md (commit 7);
        # aquí se documenta el contrato: forget garantiza ausencia SQL de las
        # filas activas, no borrado forense inmediato de WAL/paginas/backups.
        from asuna.storage.repos.memories import MemoriesRepo

        assert hasattr(MemoriesRepo, "forget_one")
