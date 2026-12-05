"""Arm 2: sugerencia del LLM sin segunda llamada, núcleo-gated. Reglas de
presentación y descarte seguro."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from asuna.core.memory.capability import (
    SUGGEST_MEMORY_TOOL_NAME,
    MemoryCapability,
)
from asuna.core.memory.retrieval import MemoryRetrievalService
from asuna.core.memory.service import MemoryService
from asuna.core.conversation import ConversationError, ConversationService
from asuna.core.scope_guard import ScopeGuard
from asuna.core.session import SessionService
from asuna.llm.gateway import LLMGateway
from asuna.llm.models import LLMResponse, ToolCallRequest, UsageMetadata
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

PERSONA_FILES = {
    "principios.md": "# Principios\nSoy ASUNA.",
    "comunicacion.md": "# Comunicación\nClara.",
    "preferencias.yaml": "idioma:\n  principal: es-MX\n",
    "limites.md": "# Límites\nNo invento.",
}


def suggestion_response(
    text: str | None, content: str, clase: str | None = None
) -> LLMResponse:
    params = {"content": content}
    if clase:
        params["clase"] = clase
    return LLMResponse(
        text=text,
        provider="fake",
        tool_calls=(
            ToolCallRequest(tool_name=SUGGEST_MEMORY_TOOL_NAME, params=params),
        ),
        usage=UsageMetadata(input_tokens=10, output_tokens=5),
    )


async def make_conv(tmp_path: Path, provider: FakeProvider):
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
        selections=MemorySelectionsRepo(db), clock=lambda: NOW,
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


class TestSuggestionPresentation:
    async def test_text_plus_suggestion_shows_both_one_call(
        self, tmp_path: Path
    ) -> None:
        provider = FakeProvider(script=[
            # The proposal now copies the user's assertion instead of a
            # model-authored third-person paraphrase.
            suggestion_response("¡Claro!", "me gusta el jazz", "preference")
        ])
        db, conv, svc = await make_conv(tmp_path, provider)
        try:
            reply = await conv.handle("s1", "hola, me gusta el jazz", now=NOW)
            assert provider.call_count == 1  # una sola llamada
            assert "¡Claro!" in reply.text
            assert "recuerde esto" in reply.text  # propuesta anexada
            # Se creó una propuesta; confirmarla activa.
            second = await conv.handle("s1", "sí", now=NOW)
            assert second.text == "Listo, ya lo recuerdo."
        finally:
            await db.close()

    async def test_only_suggestion_becomes_the_reply(self, tmp_path: Path) -> None:
        provider = FakeProvider(script=[
            suggestion_response(None, "suelo correr", "routine")
        ])
        db, conv, svc = await make_conv(tmp_path, provider)
        try:
            reply = await conv.handle("s1", "suelo correr", now=NOW)
            assert "recuerde esto" in reply.text
            assert provider.call_count == 1
        finally:
            await db.close()

    async def test_sensitive_suggestion_discarded(self, tmp_path: Path) -> None:
        provider = FakeProvider(script=[
            suggestion_response(
                "Entiendo.", "la meta de ahorro del usuario es enorme", "practical_fact"
            )
        ])
        db, conv, svc = await make_conv(tmp_path, provider)
        try:
            reply = await conv.handle("s1", "ando ahorrando", now=NOW)
            # La sugerencia sensible se descarta; queda solo el texto normal.
            assert reply.text == "Entiendo."
            assert "recuerde" not in reply.text
            assert await MemoriesRepo(db).list_active("max") == []
        finally:
            await db.close()

    async def test_only_sensitive_suggestion_no_false_confirmation(
        self, tmp_path: Path
    ) -> None:
        provider = FakeProvider(script=[
            suggestion_response(None, "la deuda del usuario con el banco es grande")
        ])
        db, conv, svc = await make_conv(tmp_path, provider)
        try:
            # A rejected tool with no answer is a provider failure, not a
            # fabricated greeting that silently loses the user's request.
            with pytest.raises(ConversationError, match="no devolvió"):
                await conv.handle("s1", "cosas de dinero", now=NOW)
            assert await MemoriesRepo(db).list_active("max") == []
        finally:
            await db.close()

    async def test_no_suggestion_is_normal_conversation(
        self, tmp_path: Path
    ) -> None:
        provider = FakeProvider(script=["Con gusto, el usuario."])
        db, conv, svc = await make_conv(tmp_path, provider)
        try:
            reply = await conv.handle("s1", "cuéntame algo", now=NOW)
            assert reply.text == "Con gusto, el usuario."
            assert provider.call_count == 1
        finally:
            await db.close()
