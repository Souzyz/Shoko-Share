"""Persona -> real conversation request; fake replies prove wiring, not tone."""
from datetime import datetime, timezone
from pathlib import Path

import pytest

from asuna.core.conversation import ConversationService
from asuna.core.session import SessionService
from asuna.llm.gateway import LLMGateway
from asuna.llm.providers.fake import FakeProvider
from asuna.memory.store import WorkingMemoryService
from asuna.persona.loader import PersonaLoader
from asuna.storage.db import Database
from asuna.storage.migrations_runner import apply_migrations
from asuna.storage.repos.memory_records import MemoryRecordsRepo
from asuna.storage.repos.session_state import SessionStateRepo

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 9, 22, 18, tzinfo=timezone.utc)
PERSONAS = [ROOT / "persona", ROOT / "src/asuna/persona/factory"]


@pytest.mark.parametrize("directory", PERSONAS, ids=["active", "factory"])
@pytest.mark.parametrize("message,rule", [
    ("What am I to you?", "Our relationship has no preset label"),
    ("Can we just hang out?", "Do not turn casual conversation into studying"),
    ("You're cute, Shoko.", "My everyday tone is distinctly tsundere"),
])
async def test_relationship_and_topic_rules_reach_request_without_erasing_memory(tmp_path, directory, message, rule):
    db = Database(tmp_path / "persona.db")
    await apply_migrations(db)
    try:
        session = SessionService(SessionStateRepo(db))
        await session.append_exchange("tone", "I have algebra homework.", "We tried one example.", at=NOW)
        memory = WorkingMemoryService(MemoryRecordsRepo(db), ttl_hours=36)
        saved = await memory.remember("el usuario likes peach tea on rainy afternoons.", now=NOW)
        provider = FakeProvider(script=["Well, you've got good taste."], capture_requests=True)
        service = ConversationService(PersonaLoader(directory), session, memory, LLMGateway(provider))
        reply = await service.handle("tone", message, now=NOW)
        request, = provider.captured_requests
        assert rule in " ".join(request.system.split())
        assert "asistente personal del usuario" not in request.system
        assert "asistente personal general del usuario" not in request.system
        assert request.messages[-1].content == message
        assert any("I have algebra homework." in item.content for item in request.messages)
        assert any(saved.content in item.content for item in request.messages)
        assert any(item.id == saved.id and item.content == saved.content for item in await memory.recent(now=NOW))
        assert reply.text == "Well, you've got good taste."
        assert reply.complete and reply.persisted and not reply.post_guard_applied
        assert (await session.load("tone")).turns[0].content == "I have algebra homework."
    finally:
        await db.close()


@pytest.mark.parametrize("directory", PERSONAS, ids=["active", "factory"])
async def test_explicit_study_request_still_reaches_provider(tmp_path, directory):
    db = Database(tmp_path / "study.db")
    await apply_migrations(db)
    try:
        answer = "Multiply each pair: x² + 3x + 2x + 6 = x² + 5x + 6."
        provider = FakeProvider(script=[answer], capture_requests=True)
        service = ConversationService(PersonaLoader(directory), SessionService(SessionStateRepo(db)),
            WorkingMemoryService(MemoryRecordsRepo(db), ttl_hours=36), LLMGateway(provider))
        reply = await service.handle("study", "Explain (x+2)(x+3).", now=NOW)
        assert len(provider.captured_requests) == 1
        assert reply.text == answer and reply.complete and not reply.post_guard_applied
    finally:
        await db.close()
