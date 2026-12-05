"""A revised request must pause the old runner before waiting for interpretation."""
import asyncio
from contextlib import asynccontextmanager

import pytest

from asuna.hands.models import TaskState
from asuna.llm.providers.fake import FakeProvider
from test_hands_conversation import compose, wait_done
from test_hands_understanding import answer
from test_conversation import NOW, db, persona_dir  # noqa: F401


class WaitingProvider(FakeProvider):
    def __init__(self, result):
        super().__init__(script=[result], capture_requests=True)
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def complete(self, request):
        self.entered.set()
        await self.release.wait()
        return await super().complete(request)


@asynccontextmanager
async def running_editor(db, persona_dir, result):
    provider = WaitingProvider(result)
    chat, _, service, desktop = compose(db, persona_dir, provider=provider, with_planner=True)
    reading, release_read = asyncio.Event(), asyncio.Event()
    original = desktop.snapshot

    async def gated_snapshot(*args, **kwargs):
        reading.set()
        await release_read.wait()
        return await original(*args, **kwargs)

    desktop.snapshot = gated_snapshot
    try:
        first = await chat.handle("s1", "Abre la aplicación de prueba y escribe «hola»", now=NOW)
        await chat.handle("s1", "sí", now=NOW)
        await asyncio.wait_for(reading.wait(), 2)
        assert service.active_snapshot().state is TaskState.WORKING
        yield chat, service, desktop, provider, release_read, first.hands_task_id
    finally:
        release_read.set()
        provider.release.set()
        await service.aclose()


@pytest.mark.parametrize("result,expected", [
    (answer({"intent": "open_app", "app": "spotify"}), "proposal"),
    (answer(question="¿Qué aplicación prefieres?"), "clarification"),
    (asyncio.TimeoutError(), "timeout"),
    (RuntimeError("synthetic failure"), "error"),
    (answer(pc=False), "chat"),
])
async def test_revision_pauses_before_model_and_never_runs_old_next_effect(db, persona_dir, result, expected):
    async with running_editor(db, persona_dir, result) as (chat, service, desktop, provider, release_read, old):
        changing = asyncio.create_task(chat.handle("s1", "Mejor abre Spotify", now=NOW))
        try:
            await asyncio.wait_for(provider.entered.wait(), 2)
            assert service.active_snapshot().state is TaskState.PAUSED
            # Let the old, read-only in-flight operation finish. Its next effect
            # must remain behind the real runner's pause check.
            release_read.set()
            provider.release.set()
            changed = await changing
            assert "type_text" not in desktop.calls
            assert all(not w.value for w in desktop.wins.values())
            if expected == "proposal":
                assert (await service.snapshot(old)).state is TaskState.STOPPED
                assert (await service.snapshot(changed.hands_task_id)).state is TaskState.PROPOSED
            else:
                assert (await service.snapshot(old)).state is TaskState.PAUSED
                assert "pausa" in changed.text.lower()
                context = chat._hands._clarifications.get("s1", service.now())
                assert context.task_context["task_id"] == old
                assert context.task_context["revision"] is True
        finally:
            changing.cancel()
            await asyncio.gather(changing, return_exceptions=True)


@pytest.mark.parametrize("command,state", [("para", TaskState.STOPPED), ("continúa", TaskState.COMPLETED)])
async def test_control_after_revision_clarification_controls_old_task(db, persona_dir, command, state):
    async with running_editor(db, persona_dir, answer(question="¿Qué aplicación prefieres?")) as args:
        chat, service, desktop, provider, release_read, old = args
        provider.release.set()
        changed = await chat.handle("s1", "Mejor otra aplicación", now=NOW)
        assert "aplicación" in changed.text
        release_read.set()
        await chat.handle("s1", command, now=NOW)
        final = await wait_done(service, old)
        assert final.state is state
        assert chat._hands._clarifications.get("s1", service.now()) is None
        assert any(w.value == "hola" for w in desktop.wins.values()) == (state is TaskState.COMPLETED)


async def test_timeout_keeps_revision_context_for_next_answer(db, persona_dir):
    async with running_editor(db, persona_dir, asyncio.TimeoutError()) as args:
        chat, service, desktop, provider, release_read, old = args
        provider.release.set()
        await chat.handle("s1", "Mejor abre Spotify", now=NOW)
        provider._script.append(answer({"intent": "open_app", "app": "spotify"}))
        release_read.set()
        changed = await chat.handle("s1", "Spotify", now=NOW)
        assert (await service.snapshot(old)).state is TaskState.STOPPED
        assert (await service.snapshot(changed.hands_task_id)).state is TaskState.PROPOSED
        assert "type_text" not in desktop.calls


async def test_other_request_does_not_pause_existing_task_while_model_waits(db, persona_dir):
    async with running_editor(db, persona_dir, answer({"intent": "open_app", "app": "spotify"})) as args:
        chat, service, desktop, provider, release_read, old = args
        changing = asyncio.create_task(chat.handle("s1", "Me gustaría abrir Spotify", now=NOW))
        try:
            await asyncio.wait_for(provider.entered.wait(), 2)
            assert service.active_snapshot().state is TaskState.WORKING
            release_read.set()
            assert (await wait_done(service, old)).state is TaskState.COMPLETED
            assert any(w.value == "hola" for w in desktop.wins.values())
            provider.release.set()
            changed = await changing
            assert (await service.snapshot(changed.hands_task_id)).state is TaskState.PROPOSED
        finally:
            changing.cancel()
            await asyncio.gather(changing, return_exceptions=True)


@pytest.mark.parametrize("text", ["Mejor otra aplicación", "Espera, mejor otro programa",
                                  "Actually use another app", "Instead open a different application"])
async def test_unnamed_replacement_never_uses_a_model_invented_target(db, persona_dir, text):
    provider = FakeProvider(script=[answer({"intent": "open_app", "app": "sample"})])
    chat, _, service, desktop = compose(db, persona_dir, provider=provider, with_planner=True)
    try:
        old = await chat.handle("s1", "Abre calculadora", now=NOW)
        reply = await chat.handle("s1", text, now=NOW)
        assert not reply.hands_task_id and "?" in reply.text
        assert provider.call_count == 0 and not desktop.calls
        assert (await service.snapshot(old.hands_task_id)).state is TaskState.PROPOSED
    finally:
        await service.aclose()


async def test_named_replacement_after_generic_words_still_reaches_interpreter(db, persona_dir):
    provider = FakeProvider(script=[answer({"intent": "open_app", "app": "spotify"})])
    chat, _, service, desktop = compose(db, persona_dir, provider=provider, with_planner=True)
    try:
        old = await chat.handle("s1", "Abre calculadora", now=NOW)
        reply = await chat.handle("s1", "Mejor otra aplicación: Spotify", now=NOW)
        assert reply.hands_task_id and provider.call_count == 1 and not desktop.calls
        assert (await service.snapshot(old.hands_task_id)).state is TaskState.REJECTED
        record = await service._journal.get(reply.hands_task_id)
        assert record.data["spec"]["params"] == [{"app": "spotify"}]
    finally:
        await service.aclose()


async def test_yes_during_revision_clarification_cannot_accept_superseded_proposal(db, persona_dir):
    chat, provider, service, desktop = compose(db, persona_dir, with_planner=True)
    try:
        old = await chat.handle("s1", "Abre calculadora", now=NOW)
        question = await chat.handle("s1", "Mejor otra aplicación", now=NOW)
        reply = await chat.handle("s1", "sí", now=NOW)
        assert reply.text == question.text
        assert (await service.snapshot(old.hands_task_id)).state is TaskState.PROPOSED
        assert not desktop.calls and provider.call_count == 0
    finally:
        await service.aclose()


async def test_cancelled_interpretation_leaves_revision_paused(db, persona_dir):
    async with running_editor(db, persona_dir, answer({"intent": "open_app", "app": "spotify"})) as args:
        chat, service, desktop, provider, release_read, old = args
        changing = asyncio.create_task(chat.handle("s1", "Mejor abre Spotify", now=NOW))
        await asyncio.wait_for(provider.entered.wait(), 2)
        changing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await changing
        assert service.active_snapshot().state is TaskState.PAUSED
        release_read.set()
        await chat.handle("s1", "para", now=NOW)
        assert (await service.snapshot(old)).state is TaskState.STOPPED
        assert "type_text" not in desktop.calls


async def test_revision_from_other_session_cannot_pause_active_task(db, persona_dir):
    async with running_editor(db, persona_dir, answer(question="¿Qué aplicación prefieres?")) as args:
        chat, service, desktop, provider, release_read, old = args
        changing = asyncio.create_task(chat.handle("another-session", "Mejor otra aplicación", now=NOW))
        try:
            await asyncio.wait_for(provider.entered.wait(), 2)
            assert service.active_snapshot().state is TaskState.WORKING
            release_read.set()
            assert (await wait_done(service, old)).state is TaskState.COMPLETED
            provider.release.set()
            await changing
            assert any(w.value == "hola" for w in desktop.wins.values())
        finally:
            changing.cancel()
            await asyncio.gather(changing, return_exceptions=True)
