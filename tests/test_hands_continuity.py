import asyncio
import json
from datetime import timedelta

from asuna.hands.models import TaskState
from asuna.llm.providers.fake import FakeProvider
from test_hands_understanding import answer
from test_hands_conversation import compose, wait_done
from test_conversation import NOW, db, persona_dir  # noqa: F401


async def test_repeat_visual_review_keeps_question_but_captures_new_page(db, persona_dir):
    from test_hands_browser_vision import VisualBrowser
    provider = FakeProvider(script=[answer({"intent": "observe_browser", "visual": True}),
        answer({"intent": "observe_browser", "visual": True}),
        answer(question="¿Qué página quieres revisar?"),
        answer({"intent": "observe_browser", "visual": True})], capture_requests=True)
    chat, _, service, _ = compose(db, persona_dir, provider=provider, with_planner=True)
    browser = VisualBrowser()
    service.ports.browser = browser
    service._settings = service.settings.model_copy(update={"browser_mode": "personal"})
    questions = []
    async def describe(capture):
        questions.append(capture.question)
        return "Descripción de prueba."
    service.ports.describe_vision = describe
    try:
        first = await chat.handle("s1", "¿Esta página tiene letras que cuesten leer?", now=NOW)
        assert first.hands_task_id, first.text
        await chat.handle("s1", "sí", now=NOW)
        await wait_done(service, first.hands_task_id)
        browser.page = browser.pages["user-2"]
        second = await chat.handle("s1", "Haz lo mismo con la página actual", now=NOW)
        assert second.hands_task_id, second.text
        await chat.handle("s1", "sí", now=NOW)
        await wait_done(service, second.hands_task_id)
        assert [target for target, _ in browser.images] == ["user-1", "user-2"]
        assert "letras que cuesten leer" in questions[1]
        assert "página actual" in questions[1]
        unclear = await chat.handle("s1", "Haz lo mismo con este", now=NOW)
        assert not unclear.hands_task_id
        revision = await chat.handle("s1", "Mejor dime qué significa el error de esta página", now=NOW)
        assert revision.hands_task_id, revision.text
        await chat.handle("s1", "sí", now=NOW)
        await wait_done(service, revision.hands_task_id)
        assert "qué significa el error" in questions[-1]
        assert "letras que cuesten leer" not in questions[-1]
    finally:
        await service.aclose()


async def test_repeat_recovers_operation_but_proposes_new_target(db, persona_dir):
    provider = FakeProvider(script=[answer({"intent": "open_app", "app": "spotify"})], capture_requests=True)
    chat, _, service, desktop = compose(db, persona_dir, provider=provider, with_planner=True)
    try:
        first = await chat.handle("s1", "Abre calculadora", now=NOW)
        await chat.handle("s1", "sí", now=NOW)
        await wait_done(service, first.hands_task_id)
        before = list(desktop.calls)
        second = await chat.handle("s1", "Haz lo mismo con Spotify", now=NOW)
        assert second.hands_task_id and second.hands_task_id != first.hands_task_id, second.text
        payload = json.loads(provider.captured_requests[-1].messages[0].content)
        assert payload["recent_task"]["user_request"] == "Abre calculadora"
        record = await service._journal.get(second.hands_task_id)
        assert record.data["spec"]["params"] == [{"app": "spotify"}]
        assert desktop.calls == before  # context is not execution permission
    finally:
        await service.aclose()


async def test_unclear_new_target_clarifies_then_replaces_pending_proposal(db, persona_dir):
    provider = FakeProvider(script=[answer({"intent": "open_app", "app": "spotify"})], capture_requests=True)
    chat, _, service, desktop = compose(db, persona_dir, provider=provider, with_planner=True)
    try:
        first = await chat.handle("s1", "Abre calculadora", now=NOW)
        question = await chat.handle("s1", "Mejor otra aplicación", now=NOW)
        assert "prefieres" in question.text and not question.hands_task_id
        assert provider.call_count == 0  # An unnamed replacement has no target to infer.
        changed = await chat.handle("s1", "Spotify", now=NOW)
        assert changed.hands_task_id, changed.text
        assert (await service.snapshot(first.hands_task_id)).state is TaskState.REJECTED
        assert (await service.snapshot(changed.hands_task_id)).state is TaskState.PROPOSED
        assert desktop.calls == []
    finally:
        await service.aclose()


async def test_repeat_does_not_borrow_another_sessions_request_or_expired_context(db, persona_dir):
    provider = FakeProvider(script=[], capture_requests=True)
    chat, _, service, desktop = compose(db, persona_dir, provider=provider, with_planner=True)
    try:
        await chat.handle("s1", "Abre calculadora", now=NOW)
        reply = await chat.handle("other", "Haz lo mismo con este", now=NOW)
        assert not reply.hands_task_id and provider.call_count == 0
        previous_clock = service._clock
        service._clock = lambda: previous_clock() + timedelta(minutes=16)
        assert await service.recent_request("s1") is None
        assert desktop.calls == []
    finally:
        await service.aclose()


async def test_revision_stops_active_task_and_requires_fresh_start(db, persona_dir):
    provider = FakeProvider(script=[answer({"intent": "open_app", "app": "spotify"})], capture_requests=True)
    chat, _, service, desktop = compose(db, persona_dir, provider=provider, with_planner=True)
    desktop.type_gate = asyncio.Event()
    try:
        first = await chat.handle("s1", "Abre la aplicación de prueba y escribe «hola»", now=NOW)
        await chat.handle("s1", "sí", now=NOW)
        for _ in range(100):
            if "type_text" in desktop.calls:
                break
            await asyncio.sleep(.01)
        assert service.active_task_id() == first.hands_task_id
        changed = await chat.handle("s1", "Mejor abre Spotify", now=NOW)
        assert changed.hands_task_id, changed.text
        assert (await service.snapshot(first.hands_task_id)).state is TaskState.STOPPED
        assert (await service.snapshot(changed.hands_task_id)).state is TaskState.PROPOSED
        assert not any(w.app == "spotify" for w in desktop.wins.values())
    finally:
        desktop.type_gate.set()
        await service.aclose()
