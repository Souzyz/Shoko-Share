"""Real conversation/DB: ordinary talk is not permission to propose a fact."""
from pathlib import Path

import pytest

from asuna.core.conversation import ConversationError
from asuna.core.memory.capability import SUGGEST_MEMORY_TOOL_NAME
from asuna.llm.providers.fake import FakeProvider
from asuna.storage.repos.memories import MemoriesRepo
from test_memory_suggestion import NOW, make_conv, suggestion_response


@pytest.mark.parametrize("utterance", [
    "Let's pretend the calendar change is done. What would you say?",
    "Propose a study plan for tonight. How can you help later?",
    "Si me gustara estudiar de noche, ¿qué plan me recomendarías?",
    'Translate this sentence: "I like jazz".',
    "In this story I prefer tea. Continue the scene.",
    "If I usually studied on Mondays, how should I organize the week?",
    "Me gusta el jazz en esta historia ficticia.",
    "¿Me gusta el jazz?",
    "Hola, ¿cómo estás?",
])
async def test_non_factual_turn_keeps_reply_and_does_not_offer_memory(tmp_path, utterance):
    provider = FakeProvider(script=["We can work through it together."], capture_requests=True)
    db, conv, _ = await make_conv(tmp_path, provider)
    try:
        reply = await conv.handle("s", utterance, now=NOW)
        assert reply.text == "We can work through it together."
        assert SUGGEST_MEMORY_TOOL_NAME not in {t.name for t in provider.captured_requests[0].tools_declared}
        assert await MemoriesRepo(db).list_active("max") == []
    finally:
        await db.close()


@pytest.mark.parametrize("source,candidate", [
    ("Hola, me gusta el jazz.", "me gusta el jazz"),
    ("I prefer short study sessions.", "I prefer short study sessions"),
    ("I usually study on Mondays.", "I usually study on Mondays"),
    ("Suelo estudiar por la mañana.", "Suelo estudiar por la mañana"),
    ("No me gusta el jazz.", "No me gusta el jazz"),
    ("I don't like coffee.", "I don't like coffee"),
    ("Mi hermana se llama Ana.", "Mi hermana se llama Ana"),
    ("My sister's name is Ana.", "My sister's name is Ana"),
])
async def test_literal_personal_statement_can_be_proposed_and_confirmed(tmp_path, source, candidate):
    provider = FakeProvider(script=[suggestion_response("Understood.", candidate, "preference")], capture_requests=True)
    db, conv, _ = await make_conv(tmp_path, provider)
    try:
        reply = await conv.handle("s", source, now=NOW)
        assert "recuerde esto" in reply.text
        assert len(provider.captured_requests) == 1
        assert await MemoriesRepo(db).list_active("max") == []
        confirmation = await conv.handle("s", "sí", now=NOW)
        assert confirmation.text == "Listo, ya lo recuerdo."
        assert len(await MemoriesRepo(db).list_active("max")) == 1
        assert provider.call_count == 1
    finally:
        await db.close()


@pytest.mark.parametrize("candidate", [
    "Me gusta el rock",  # invented object
    "Me gusta el jazz y estudio en Madrid",  # extra claim
    "gusta el jazz",  # loses who/negation, not a full source assertion
])
async def test_candidate_cannot_add_to_or_reframe_source(tmp_path, candidate):
    provider = FakeProvider(script=[suggestion_response("Qué buena música.", candidate, "preference")])
    db, conv, _ = await make_conv(tmp_path, provider)
    try:
        reply = await conv.handle("s", "Me gusta el jazz.", now=NOW)
        assert reply.text == "Qué buena música."
        assert not await conv._memories.has_pending("s")
        assert await MemoriesRepo(db).list_active("max") == []
    finally:
        await db.close()


@pytest.mark.parametrize("source", ["I prefer therapy for my anxiety.", "I like my bank loan."])
async def test_sensitive_english_source_is_not_suggested(tmp_path, source):
    provider = FakeProvider(script=[suggestion_response("I hear you.", source, "preference")], capture_requests=True)
    db, conv, _ = await make_conv(tmp_path, provider)
    try:
        reply = await conv.handle("s", source, now=NOW)
        assert reply.text == "I hear you."
        assert not provider.captured_requests[0].tools_declared
        assert not await conv._memories.has_pending("s")
    finally:
        await db.close()


async def test_rejected_tool_only_reply_is_an_error_not_a_fabricated_greeting(tmp_path):
    provider = FakeProvider(script=[suggestion_response(None, "Me gusta el rock", "preference")])
    db, conv, _ = await make_conv(tmp_path, provider)
    try:
        with pytest.raises(ConversationError, match="no devolvió"):
            await conv.handle("s", "Me gusta el jazz.", now=NOW)
        assert not await conv._memories.has_pending("s")
        assert not (await conv._session.load("s")).turns
        assert provider.call_count == 1
    finally:
        await db.close()


async def test_explicit_remember_still_uses_confirmation_without_llm(tmp_path: Path):
    provider = FakeProvider(script=[])
    db, conv, _ = await make_conv(tmp_path, provider)
    try:
        proposal = await conv.handle("s", "Recuerda que prefiero sesiones de veinte minutos.", now=NOW)
        assert "prefiero sesiones" in proposal.text
        await conv.handle("s", "sí", now=NOW)
        assert len(await MemoriesRepo(db).list_active("max")) == 1
        assert provider.call_count == 0
    finally:
        await db.close()
