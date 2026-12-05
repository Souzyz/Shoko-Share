"""Natural language must reach the real proposal/runner, not just a parser."""
import json
from datetime import timedelta
import pytest

from asuna.hands.models import TaskIntent, TaskState
from asuna.hands.planner import ModelPlanner
from asuna.llm.gateway import LLMGateway
from asuna.llm.providers.fake import FakeProvider
from asuna.llm.providers.openai import OpenAIProvider
from test_openai_provider import FakeClient, MODEL, request, text_response
from test_hands_conversation import compose, wait_done
from test_hands_browser_vision import VisualBrowser
from test_conversation import NOW, db, persona_dir  # noqa: F401


def answer(*steps, question="", pc=True):
    return json.dumps({"is_pc_task": pc, "question": question, "steps": list(steps)})


async def test_openai_actually_transmits_the_interpretation_schema():
    client = FakeClient(result=text_response(answer({"intent": "open_app", "app": "spotify"})))
    provider = OpenAIProvider(client, MODEL)
    schema = {"type": "object", "properties": {"is_pc_task": {"type": "boolean"}},
              "required": ["is_pc_task"]}
    await provider.complete(request(response_schema=schema))
    assert provider.supports_structured_output
    assert client.responses.calls[0]["text"]["format"]["schema"]["properties"] == schema["properties"]
    assert client.responses.calls[0]["store"] is False


async def test_indirect_request_reaches_model_and_only_proposes(db, persona_dir):
    provider = FakeProvider(script=[answer({"intent": "open_app", "app": "spotify"})], capture_requests=True)
    chat, _, service, desktop = compose(db, persona_dir, provider=provider, with_planner=True)
    try:
        reply = await chat.handle("s1", "Me vendría bien tener Spotify a la mano", now=NOW)
        assert reply.hands_task_id and reply.llm_called, reply.text
        pending = await service.pending("s1")
        record = await service._journal.get(pending.task_id)
        assert record.data["spec"]["intents"] == ["open_app"]
        assert provider.call_count == 1 and desktop.calls == []
    finally:
        await service.aclose()


async def test_clarification_answer_keeps_the_request_without_executing(db, persona_dir):
    provider = FakeProvider(script=[answer(question="¿Qué canción quieres escuchar?"),
        answer({"intent": "spotify", "operation": "search_play", "query": "Clair de lune"})], capture_requests=True)
    chat, _, service, desktop = compose(db, persona_dir, provider=provider, with_planner=True)
    try:
        first = await chat.handle("s1", "Tengo ganas de escuchar música", now=NOW)
        assert "canción" in first.text and first.hands_task_id is None
        second = await chat.handle("s1", "Clair de lune", now=NOW)
        assert second.hands_task_id and "Clair de lune" in second.text, second.text
        assert "Tengo ganas" in provider.captured_requests[-1].messages[0].content
        assert not desktop.calls
    finally:
        await service.aclose()


async def test_visual_question_reaches_local_vision_through_chat_and_runner(db, persona_dir):
    text = "¿Qué opinas del diseño de esta página?"
    provider = FakeProvider(script=[answer({"intent": "observe_browser", "visual": True})], capture_requests=True)
    chat, _, service, desktop = compose(db, persona_dir, provider=provider, with_planner=True)
    browser = VisualBrowser()
    service.ports.browser = browser
    service._settings = service.settings.model_copy(update={"browser_mode": "personal"})
    vision_provider = FakeProvider(script=[json.dumps({"description": "El fondo azul tiene poco contraste."})], capture_requests=True)
    vision = ModelPlanner(LLMGateway(vision_provider), supports_images=True)
    service.ports.describe_vision = vision.describe
    try:
        proposal = await chat.handle("s1", text, now=NOW)
        assert proposal.hands_task_id, proposal.text
        assert not browser.images
        await chat.handle("s1", "sí", now=NOW)
        result = await wait_done(service, proposal.hands_task_id)
        assert result.state is TaskState.COMPLETED, result.report
        assert "poco contraste" in result.report
        local_request = vision_provider.captured_requests[0]
        assert text in local_request.messages[0].content
        assert local_request.messages[0].images
        assert not provider.captured_requests[0].messages[0].images
    finally:
        await service.aclose()


@pytest.mark.parametrize("mode", ["cancel", "expired", "different_session", "unrelated"])
async def test_clarification_does_not_follow_the_user_into_other_contexts(db, persona_dir, mode):
    provider = FakeProvider(script=[answer(question="¿Qué canción quieres?"), answer(pc=False), "charla"], capture_requests=True)
    chat, _, service, desktop = compose(db, persona_dir, provider=provider, with_planner=True)
    try:
        await chat.handle("s1", "Tengo ganas de escuchar música", now=NOW)
        if mode == "cancel":
            cancelled = await chat.handle("s1", "olvídalo", now=NOW)
            assert not cancelled.llm_called
        elif mode == "expired":
            future = service.now() + timedelta(minutes=11)
            service._clock = lambda: future
        elif mode == "unrelated":
            await chat.handle("s1", "Mejor hablemos de mi día", now=NOW)
        before = provider.call_count
        reply = await chat.handle("s2" if mode == "different_session" else "s1", "Clair de lune", now=NOW)
        assert not reply.hands_task_id and provider.call_count == before + 1
        assert provider.captured_requests[-1].response_schema is None
        assert desktop.calls == []
    finally:
        await service.aclose()


async def test_natural_image_followup_pins_the_same_pixels(db, persona_dir):
    provider = FakeProvider(script=[answer({"intent": "read_file", "reference": "last_image"})], capture_requests=True)
    chat, _, service, _ = compose(db, persona_dir, provider=provider, with_planner=True)
    browser = VisualBrowser()
    service.ports.browser = browser
    service._settings = service.settings.model_copy(update={"browser_mode": "personal"})
    questions = []
    async def vision(capture):
        questions.append(capture.question)
        return "El azul ocupa toda la imagen."
    service.ports.describe_vision = vision
    try:
        first = await chat.handle("s1", "Mira mi pestaña", now=NOW)
        await chat.handle("s1", "sí", now=NOW)
        await wait_done(service, first.hands_task_id)
        browser.page = browser.pages["user-2"]
        second = await chat.handle("s1", "¿Por qué esa imagen se ve tan rara?", now=NOW)
        assert second.hands_task_id, second.text
        assert "last_image" in provider.captured_requests[0].messages[0].content
        await chat.handle("s1", "sí", now=NOW)
        final = await wait_done(service, second.hands_task_id)
        assert final.state is TaskState.COMPLETED
        assert [tab for tab, _ in browser.images] == ["user-1", "user-1"]
        assert questions[-1] == "¿Por qué esa imagen se ve tan rara?"
    finally:
        await service.aclose()


async def test_music_clarification_reaches_verified_player_recipe(db, persona_dir):
    from test_hands_spotify import SpotifyDesktop
    provider = FakeProvider(script=[answer(question="¿Qué quieres escuchar?"),
        answer({"intent": "spotify", "operation": "search_play", "query": "Luna"})], capture_requests=True)
    chat, _, service, _ = compose(db, persona_dir, provider=provider, with_planner=True)
    desktop = SpotifyDesktop()
    service.ports.desktop = desktop
    try:
        await chat.handle("s1", "Tengo ganas de escuchar música", now=NOW)
        proposal = await chat.handle("s1", "Luna", now=NOW)
        assert not desktop.calls
        await chat.handle("s1", "sí", now=NOW)
        result = await wait_done(service, proposal.hands_task_id)
        assert result.state is TaskState.COMPLETED, result.report
        assert desktop.query.casefold() == "luna" and desktop.playing
        assert provider.call_count == 2
    finally:
        await service.aclose()


@pytest.mark.parametrize("text", ["Hola, ¿cómo estás?", "Mi amigo dijo: abre Spotify", "Cómo puedo abrir Spotify",
    "Mira mi pantalla mañana", "Recuérdame abrir Spotify", "```python\nopen('a')\n```"])
def test_ordinary_quoted_code_and_future_text_does_not_get_semantic_pc_routing(text):
    from asuna.hands.understanding import relevant
    assert not relevant(text)


def test_strict_schema_does_not_erase_tool_arguments_or_mutate_shared_schema():
    from asuna.llm.providers.openai import _response_schema
    schema = {"type": "object", "properties": {"name": {"type": "string"}}, "required": []}
    converted, strict = _response_schema(schema)
    assert strict and converted["additionalProperties"] is False
    assert converted["required"] == ["name"] and converted["properties"]["name"]["anyOf"][-1] == {"type": "null"}
    assert "additionalProperties" not in schema and schema["required"] == []
    tools = {"type": "object", "properties": {"params": {"type": "object"}}}
    converted, strict = _response_schema(tools)
    assert not strict and converted == tools


@pytest.mark.parametrize("step", [
    {"intent": "browse", "url": "https://example.com/private/guess"},
    {"intent": "spotify", "operation": "search_play", "query": "invented"},
    {"intent": "read_file", "path": "C:\\secret\\a.png"},
    {"intent": "browser_tabs", "operation": "switch", "index": -1},
    {"intent": "run_command", "command": "invented command"},
])
def test_generated_parameters_are_not_promoted_into_user_intent(step):
    from asuna.hands.planner import validate_interpretation
    assert validate_interpretation("mira https://example.com", {"steps": [step]}) is None


async def test_provider_factory_keeps_certificate_and_hostname_verification(tmp_path, persona_dir):
    import ssl
    from asuna.app import build_provider
    from test_app_composition import make_settings
    provider = build_provider(make_settings(tmp_path, persona_dir, provider="openai", api_key="test-key"))
    try:
        context = provider._client._client._transport._pool._ssl_context
        assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
    finally:
        await provider.close()


@pytest.mark.parametrize("value,want", [
    ('["Falta el archivo.", "Revisa su nombre."]}', "Falta el archivo. Revisa su nombre."),
    ('"El texto tiene poco contraste.", "uncertainty": 0.2}', "El texto tiene poco contraste."),
    ('"El texto tiene poco contraste."}', "El texto tiene poco contraste."),
    ('El botón dice "Guardar".', 'El botón dice "Guardar".'),
    ('{"description":"Falta el archivo."}', 'Falta el archivo.'),
])
def test_local_vision_returns_prose_without_nested_json_debris(value, want):
    from asuna.hands.planner import _description_text
    assert _description_text(value) == want


async def test_attached_pdf_still_owns_natural_document_followup(db, persona_dir, tmp_path):
    from test_pdf_documents import compose as compose_pdf, write_pdf
    from asuna.hands.capability import HandsCapability
    chat, provider, documents, _ = compose_pdf(db, persona_dir)
    await chat.handle("s1", "Hola", now=NOW)
    path = write_pdf(tmp_path / "selected.pdf", ("SELECTED SOURCE MUST WIN",))
    await documents.attach("s1", str(path))
    semantic = FakeProvider(script=[answer({"intent": "read_file", "reference": "last_file"})])
    _, _, hands, _ = compose(db, persona_dir, provider=semantic, with_planner=True)
    chat._hands = HandsCapability(hands)
    try:
        reply = await chat.handle("s1", "Me vendría bien que me explicaras ese archivo", now=NOW)
        assert not reply.hands_task_id
        assert "SELECTED SOURCE MUST WIN" in " ".join(m.content for m in provider.captured_requests[-1].messages), reply.text
        assert await hands.pending("s1") is None
    finally:
        await hands.aclose()
