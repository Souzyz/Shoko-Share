"""Microfix: el clasificador reconoce la contracción natural «lo del …» en
QUERY/CORRECT/FORGET (además de «lo de …» y «lo que …»). Las tres frases
exactas del smoke enrutan al núcleo (provider="core"), sin llamar al proveedor,
sin duplicar mutaciones y sin filtrar contenido privado."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from asuna.core.memory.capability import MemoryCapability
from asuna.core.memory.intent import (
    MemoryIntentKind,
    classify_memory_intent,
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
TRAP = "AZULTRAMPA"
SUBJECT = "color temporal de prueba"

PERSONA_FILES = {
    "principios.md": "# Principios\nSoy ASUNA.",
    "comunicacion.md": "# Comunicación\nClara.",
    "preferencias.yaml": "idioma:\n  principal: es-MX\n",
    "limites.md": "# Límites\nNo invento.",
}

# Las tres frases EXACTAS del smoke.
SHOW_PHRASE = "Muéstrame lo del color temporal de prueba."
CORRECT_PHRASE = "Corrige lo del color temporal de prueba."
FORGET_PHRASE = "Olvida lo del color temporal de prueba."


class Clock:
    def __init__(self, m: datetime) -> None:
        self.m = m

    def __call__(self) -> datetime:
        return self.m

    def advance(self, **k: int) -> None:
        self.m = self.m + timedelta(**k)


async def make_conv(tmp_path: Path, provider: FakeProvider, clock: Clock):
    persona = tmp_path / "persona"
    persona.mkdir()
    for n, c in PERSONA_FILES.items():
        (persona / n).write_text(c, encoding="utf-8")
    db = Database(tmp_path / "asuna.db")
    await apply_migrations(db)
    crypto, digest = FieldCrypto(KEY), KeyedDigest(KEY)
    svc = MemoryService(
        MemoriesRepo(db), MemoryExclusionsRepo(db),
        ProposalReservationsRepo(db), crypto, digest, owner_id="max",
        selections=MemorySelectionsRepo(db), clock=clock,
    )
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
    return db, conv, svc


async def _seed_memory(conv: ConversationService, clock: Clock) -> None:
    await conv.handle(
        "s1", f"recuerda que mi {SUBJECT} es {TRAP}", now=clock()
    )
    await conv.handle("s1", "sí", now=clock())


def _assert_core(reply) -> None:
    assert reply.provider == "core"
    assert reply.llm_called is False


class TestClassification:
    def test_exact_smoke_phrases_classify(self) -> None:
        show = classify_memory_intent(SHOW_PHRASE)
        assert show is not None and show.kind is MemoryIntentKind.QUERY
        assert show.subject == SUBJECT  # sin punto final
        corr = classify_memory_intent(CORRECT_PHRASE)
        assert corr is not None and corr.kind is MemoryIntentKind.CORRECT
        assert corr.subject == SUBJECT
        forget = classify_memory_intent(FORGET_PHRASE)
        assert forget is not None and forget.kind is MemoryIntentKind.FORGET
        assert forget.subject == SUBJECT

    def test_final_punctuation_not_in_subject(self) -> None:
        for phrase in (SHOW_PHRASE, CORRECT_PHRASE, FORGET_PHRASE):
            subject = classify_memory_intent(phrase).subject
            assert subject is not None
            assert not subject.endswith((".", ",", ";", ":", "!", "?"))

    def test_lo_de_variants_still_work(self) -> None:
        # Las variantes previas "lo de" / "lo que" siguen reconociéndose.
        assert classify_memory_intent("Muéstrame lo de Leo").kind is MemoryIntentKind.QUERY
        assert classify_memory_intent("corrige lo de Ana").kind is MemoryIntentKind.CORRECT
        assert classify_memory_intent("olvida lo de Beto").kind is MemoryIntentKind.FORGET
        assert classify_memory_intent("olvida lo que sabes de Ceci").kind is not None
        # El asunto de "lo de" sigue extrayéndose limpio.
        assert classify_memory_intent("corrige lo de Ana").subject == "Ana"


class TestConversationalLoDel:
    async def test_show_lo_del_no_provider(self, tmp_path: Path) -> None:
        provider = FakeProvider(script=["NO-DEBE-LLAMARSE"])
        clock = Clock(NOW)
        db, conv, svc = await make_conv(tmp_path, provider, clock)
        try:
            await _seed_memory(conv, clock)
            assert provider.call_count == 0
            reply = await conv.handle("s1", SHOW_PHRASE, now=clock())
            _assert_core(reply)
            assert TRAP in reply.text  # muestra el recuerdo
            assert provider.call_count == 0  # jamás toca el proveedor
        finally:
            await db.close()

    async def test_correct_lo_del_flow_no_provider(self, tmp_path: Path) -> None:
        provider = FakeProvider(script=["NO-DEBE-LLAMARSE"])
        clock = Clock(NOW)
        db, conv, svc = await make_conv(tmp_path, provider, clock)
        try:
            await _seed_memory(conv, clock)
            # Inicia el flujo de corrección (multipaso), sin proveedor.
            start = await conv.handle("s1", CORRECT_PHRASE, now=clock())
            _assert_core(start)
            assert "debería quedar" in start.text.lower()
            # Nuevo contenido → vista previa.
            preview = await conv.handle(
                "s1", f"Mi {SUBJECT} es violeta", now=clock()
            )
            _assert_core(preview)
            assert "violeta" in preview.text and "Confirmo" in preview.text
            # Confirmación.
            done = await conv.handle("s1", "sí", now=clock())
            _assert_core(done)
            assert done.text == "Listo, lo corregí."
            # Sin duplicar: sigue habiendo UN solo recuerdo, con el valor nuevo.
            active = await MemoriesRepo(db).list_active("max")
            assert len(active) == 1
            view = await svc._view(active[0].id)
            assert "violeta" in view.content and TRAP not in view.content
            assert provider.call_count == 0
        finally:
            await db.close()

    async def test_forget_lo_del_flow_no_provider(self, tmp_path: Path) -> None:
        provider = FakeProvider(script=["NO-DEBE-LLAMARSE"])
        clock = Clock(NOW)
        db, conv, svc = await make_conv(tmp_path, provider, clock)
        try:
            await _seed_memory(conv, clock)
            assert len(await MemoriesRepo(db).list_active("max")) == 1
            # Inicia el flujo de olvido (vista previa + confirmación), sin LLM.
            start = await conv.handle("s1", FORGET_PHRASE, now=clock())
            _assert_core(start)
            assert "olvid" in start.text.lower()
            done = await conv.handle("s1", "sí", now=clock())
            _assert_core(done)
            assert "lo olvidé" in done.text
            # Sin duplicar: quedó en cero (una sola mutación).
            assert await MemoriesRepo(db).list_active("max") == []
            assert provider.call_count == 0
        finally:
            await db.close()

    async def test_lo_del_flows_log_no_private_content(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        provider = FakeProvider(script=["NO-DEBE-LLAMARSE"])
        clock = Clock(NOW)
        db, conv, svc = await make_conv(tmp_path, provider, clock)
        try:
            with caplog.at_level(logging.DEBUG):
                await _seed_memory(conv, clock)
                await conv.handle("s1", SHOW_PHRASE, now=clock())
                await conv.handle("s1", CORRECT_PHRASE, now=clock())
                await conv.handle("s1", f"Mi {SUBJECT} es verde", now=clock())
                await conv.handle("s1", "sí", now=clock())
                await conv.handle("s1", FORGET_PHRASE, now=clock())
                await conv.handle("s1", "sí", now=clock())
            assert TRAP not in caplog.text
            assert "verde" not in caplog.text
            # El repr del intent tampoco filtra el asunto.
            intent = classify_memory_intent(SHOW_PHRASE)
            assert SUBJECT not in repr(intent)
            assert provider.call_count == 0
        finally:
            await db.close()
