"""el usuario's English-first voice preference: real Persona -> request -> Fish.

Fake replies prove wiring, not the language ability of the local model.
No live microphone, provider credentials or network are used here.
"""
from datetime import datetime, timezone
import json
from pathlib import Path

import httpx
import pytest

from asuna.config.voice import VoiceSettings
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
from asuna.voice.fish import FishSpeech
from asuna.voice.text import spoken_text

ROOT = Path(__file__).resolve().parents[1]
PERSONAS = [ROOT / "persona", ROOT / "src/asuna/persona/factory"]
NOW = datetime(2026, 9, 14, 12, tzinfo=timezone.utc)
ENGLISH_RULE = "I reply in natural English by default, even when el usuario writes or speaks Spanish."


@pytest.mark.parametrize("directory", PERSONAS, ids=["active", "factory"])
def test_real_preferences_are_english_without_following_input_language(directory):
    persona = PersonaLoader(directory).load()
    assert persona.preferencias["idioma"]["principal"] == "en"
    assert persona.preferencias["idioma"]["responder_en_idioma_del_mensaje"] is False
    assert persona.preferencias["idioma"]["cambiar_solo_por_peticion_explicita"] is True
    assert "Write the answer in English" in persona.preferencias["idioma"]["response_rule"]


@pytest.mark.parametrize("directory", PERSONAS, ids=["active", "factory"])
def test_language_rule_and_examples_do_not_compete(directory):
    text = " ".join(PersonaLoader(directory).load().comunicacion.split())
    assert ENGLISH_RULE in text
    assert "only when el usuario explicitly asks" in text
    assert "earlier turns" in text
    assert "phonetic accent" in text
    assert "respondo en el idioma que el usuario use" not in text
    assert "Hablo español mexicano natural" not in text
    assert "Good to hear from you, el usuario." in text
    assert "Gracias, el usuario, qué lindo." not in text


@pytest.mark.parametrize("message", [
    "Hola, ¿cómo estás?",
    "Ayúdame con (x+2)(x+3).",
    "Por esta vez contesta en español, ¿qué es un binomio?",
])
async def test_rule_reaches_real_request_without_translating_user_or_history(tmp_path, message):
    # The third case proves the user's override still reaches the model;
    # it does NOT assert that a fake provider knows how to follow it.
    db = Database(tmp_path / "english.db")
    await apply_migrations(db)
    try:
        session = SessionService(SessionStateRepo(db))
        await session.append_exchange("english", "Hola", "Hola, el usuario.", at=NOW)
        provider = FakeProvider(script=["Let's take it one step at a time."], capture_requests=True)
        service = ConversationService(
            persona_loader=PersonaLoader(PERSONAS[0]), session=session,
            working_memory=WorkingMemoryService(MemoryRecordsRepo(db), ttl_hours=36),
            gateway=LLMGateway(provider),
        )
        reply = await service.handle("english", message, now=NOW)
        request, = provider.captured_requests
        assert ENGLISH_RULE in " ".join(request.system.split())
        assert "principal: en" in request.system
        assert "responder_en_idioma_del_mensaje: no" in request.system
        assert "A Spanish question is NOT a request for a Spanish answer." in request.system
        assert request.messages[-1].content == message
        assert any(m.content == "Hola, el usuario." for m in request.messages)
        assert reply.persisted and reply.complete and not reply.post_guard_applied
        assert reply.text == "Let's take it one step at a time."
    finally:
        await db.close()


async def test_english_answer_is_the_fish_input_without_another_translation_call():
    requests = []
    def handle(request):
        requests.append(request)
        return httpx.Response(200, headers={"content-type": "audio/pcm"}, content=b"\0\0")
    speech = FishSpeech(
        VoiceSettings(fish_api_key="fictional-key", fish_voice_id="fictional-voice"),
        transport=httpx.MockTransport(handle),
    )
    try:
        chunks = [chunk async for chunk in speech.stream(spoken_text("**Hello, el usuario.**"))]
        assert b"".join(chunks) == b"\0\0"
        request, = requests
        assert json.loads(request.content)["text"] == "Hello, el usuario."
    finally:
        await speech.aclose()


def test_english_output_does_not_force_the_microphone_to_english():
    assert VoiceSettings().stt_language == "auto"
