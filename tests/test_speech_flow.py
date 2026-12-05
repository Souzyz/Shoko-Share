import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from asuna.core.speech import SentenceBuffer, SpeechAdmission
from asuna.core.scope_guard import ScopeGuard
from asuna.llm.models import ChatMessage, LLMRequest
from asuna.llm.providers.local import LocalProvider
from asuna.llm.providers.base import LLMInvalidResponseError
from test_conversation import db, persona_dir, build_service, NOW, session_turn_count
from test_voice_desktop import voice, settled


class Observer:
    def __init__(self):
        self.parts = []
        self.cancelled = False
        self.ready = asyncio.Event()
    def offer(self, text):
        self.parts.append(text)
        self.ready.set()
    def cancel(self):
        self.cancelled = True


@pytest.mark.parametrize("chunks,expected", [
    (["Hello", ". Next ", "phrase. ", "Tail"], ["Hello. ", "Next phrase. "]),
    (["It is 3.", "14 today. ", "Tail"], ["It is 3.14 today. "]),
    (["Ask Dr. ", "Smith first. ", "Tail"], ["Ask Dr. Smith first. "]),
    (["Ask Dr. ", "A. Smith first. ", "Tail"], ["Ask Dr. A. Smith first. "]),
    (["Hola. ¿Qué tal? ", "Bien"], ["Hola. ", "¿Qué tal? "]),
    (["```python\nprint('Hello. ')\n```"], []),
    (["A [link. ", "](https://example.test). "], []),
    (["Use $x. ", "y$. "], []),
    (["Hello!"], []),
])
def test_sentence_boundaries(chunks, expected):
    buffer = SentenceBuffer()
    assert [p for chunk in chunks for p in buffer.push(chunk)] == expected
    assert "".join(expected) + buffer.pending == "".join(chunks)


def test_review_prevents_unverified_speech_and_preserves_good_control():
    observer = Observer()
    admission = SpeechAdmission(observer, ScopeGuard())
    admission.push("I sent the email for you. ")
    assert observer.cancelled and observer.parts == []
    control = Observer()
    SpeechAdmission(control, ScopeGuard()).push("Let's talk about your studies. ")
    assert control.parts == ["Let's talk about your studies. "] and not control.cancelled


def ndjson(content, *, done=False, **kw):
    return (json.dumps({"model": "local-test", "done": done,
        "message": {"role": "assistant", "content": content}, **kw}) + "\n").encode()


class GateStream(httpx.AsyncByteStream):
    def __init__(self, release, *, bad=False):
        self.release = release
        self.bad = bad
        self.closed = False
    async def __aiter__(self):
        yield ndjson("Good to hear from you. ")
        await self.release.wait()
        if self.bad:
            yield b"not json\n"
        else:
            yield ndjson("Let's take it easy.")
            yield ndjson("", done=True, done_reason="stop", prompt_eval_count=20, eval_count=12)
    async def aclose(self): self.closed = True


@pytest.mark.parametrize("bad", [False, True])
async def test_real_core_and_local_transport_deliver_sentence_before_completion(db, persona_dir, bad):
    release = asyncio.Event()
    network = GateStream(release, bad=bad)
    requests = []
    def transport(req):
        requests.append(json.loads(req.content))
        return httpx.Response(200, stream=network)
    client = httpx.AsyncClient(base_url="http://127.0.0.1:11434", transport=httpx.MockTransport(transport))
    provider = LocalProvider(client, "local-test", stream=False)
    service = build_service(db, persona_dir, provider)
    observer = Observer()
    task = asyncio.create_task(service.handle("speech", "hola", now=NOW, on_speech=observer))
    try:
        await asyncio.wait_for(observer.ready.wait(), 2)
        assert not task.done() and observer.parts == ["Good to hear from you. "]
        assert requests[0]["stream"] is True
        assert await session_turn_count(db, "speech") == 0
        release.set()
        if bad:
            with pytest.raises(LLMInvalidResponseError):
                await task
            assert observer.cancelled
            assert await session_turn_count(db, "speech") == 0
        else:
            reply = await task
            assert reply.persisted and reply.complete
            assert reply.text == "Good to hear from you. Let's take it easy."
            assert await session_turn_count(db, "speech") == 2
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        await client.aclose()
    assert network.closed


async def test_progressive_voice_starts_before_final_and_never_replays_prefix(voice):
    voice.bar.speak.setChecked(True)
    turn = voice.begin_turn()
    turn.offer("Hello there. ")
    for _ in range(30):
        await asyncio.sleep(0)
        if voice.player.audio:
            break
    assert voice.player.audio and voice.tts.calls == ["Hello there."]
    turn.finish("Hello there. How are you?")
    await settled(voice)
    assert voice.tts.calls == ["Hello there.", "How are you?"]
    assert not voice.player.active
    await voice.aclose()


async def test_stopped_turn_drops_late_phrases_and_final_reply(voice):
    voice.bar.speak.setChecked(True)
    turn = voice.begin_turn()
    turn.offer("Hello. ")
    voice.stop()
    turn.offer("Should not speak. ")
    turn.finish("Hello. Should not speak.")
    await settled(voice)
    assert voice.tts.calls == []
    await voice.aclose()


async def test_speech_budget_applies_across_sentences(voice):
    voice.bar.speak.setChecked(True)
    voice.settings.max_text_bytes = 100
    turn = voice.begin_turn()
    turn.offer("a" * 70)
    turn.offer("b" * 40)
    assert turn.cancelled
    await settled(voice)
    assert voice.tts.calls == []
    await voice.aclose()


async def test_two_turns_do_not_mix_audio(voice):
    voice.bar.speak.setChecked(True)
    old = voice.begin_turn()
    old.offer("Old. ")
    new = voice.begin_turn()
    new.finish("New.")
    old.finish("Old. Late.")
    await settled(voice)
    assert voice.tts.calls == ["New."]
    await voice.aclose()


async def test_provider_failure_closes_turn_without_replaying_on_finish(voice):
    async def fail(text):
        raise RuntimeError("fake provider failure")
        yield b""
    voice.tts.stream = fail
    voice.bar.speak.setChecked(True)
    turn = voice.begin_turn()
    turn.offer("First. ")
    await settled(voice)
    assert turn.cancelled
    turn.finish("First. Last.")
    assert not voice._tasks
    assert "no pude" in voice.bar.status.text().lower()
    await voice.aclose()


@pytest.mark.parametrize("bad", [False, True])
async def test_desktop_to_facade_core_http_and_fish_stream_with_real_binder(db, persona_dir, voice, bad):
    from asuna.interfaces.desktop.app import ensure_conversation
    from asuna.interfaces.presentation.facade import PresentationFacade
    from asuna.core.session import SessionService
    from asuna.storage.repos.session_state import SessionStateRepo
    from asuna.llm.budget import BudgetService
    from asuna.storage.repos.usage_costs import UsageCostsRepo
    from asuna.config.settings import BudgetSettings
    from asuna.voice.fish import FishSpeech
    release = asyncio.Event()
    network = GateStream(release, bad=bad)
    llm_client = httpx.AsyncClient(base_url="http://127.0.0.1:11434", transport=httpx.MockTransport(
        lambda req: httpx.Response(200, stream=network)))
    core = build_service(db, persona_dir, LocalProvider(llm_client, "local-test", stream=False))
    session = SessionService(SessionStateRepo(db))
    await session.create_session("flow", NOW)
    facade = PresentationFacade(provider_name="local", conversation=core, session=session,
        budget=BudgetService(UsageCostsRepo(db), BudgetSettings(), "America/Mexico_City"), clock=lambda: NOW)
    fish_requests = []
    def fish_http(req):
        fish_requests.append(json.loads(req.content)["text"])
        return httpx.Response(200, headers={"content-type": "audio/pcm"}, content=b"\1\0" * 512)
    voice.tts = FishSpeech(voice.settings, transport=httpx.MockTransport(fish_http))
    tasks = []
    def spawn(coro):
        task = asyncio.create_task(coro)
        tasks.append(task)
        return task
    controller = ensure_conversation({}, view=voice.view, facade=facade, availability="disponible",
                                     spawn=spawn, on_ember=lambda _: None, on_chip=lambda _: None)
    try:
        await asyncio.gather(*tasks)
        voice.bar.speak.setChecked(True)
        voice.view.send_requested.emit("hola")
        async with asyncio.timeout(3):
            while not voice.player.audio:
                await asyncio.sleep(0)
        assert fish_requests == ["Good to hear from you."]
        assert await session_turn_count(db, "flow") == 0
        release.set()
        await asyncio.gather(*tasks)
        await settled(voice)
        assert await session_turn_count(db, "flow") == (0 if bad else 2)
        assert len(fish_requests) == (1 if bad else 2)
        if not bad:
            assert fish_requests[-1] == "Let's take it easy."
        assert not voice.player.active
    finally:
        release.set()
        await controller.aclose()
        await voice.aclose()
        await llm_client.aclose()
    assert network.closed and not voice._tasks


async def test_segment_budget_exact_boundary_does_not_cancel_finished_turn(voice):
    voice.settings.max_speech_segments = 1
    voice.bar.speak.setChecked(True)
    turn = voice.begin_turn()
    turn.offer("Hello. ")
    turn.finish("Hello.")
    assert not turn.cancelled
    await settled(voice)
    assert voice.tts.calls == ["Hello."]
    await voice.aclose()


async def test_complex_text_waits_for_final_projection(voice):
    voice.bar.speak.setChecked(True)
    turn = voice.begin_turn()
    admission = SpeechAdmission(turn, ScopeGuard())
    admission.push("Try `print('Hello. ')` first. ")
    assert voice.tts.calls == []
    turn.finish("Try `print('Hello. ')` first.")
    await settled(voice)
    assert len(voice.tts.calls) == 1 and "`" not in voice.tts.calls[0]
    await voice.aclose()


async def test_phrase_gesture_waits_for_player_marker_and_obsolete_marker_is_inert(voice):
    from asuna.core.avatar import AvatarGesture
    markers, gestures = [], []
    voice.player.at_next_audio = markers.append
    voice.view.present_avatar_gesture = gestures.append
    voice.bar.speak.setChecked(True)
    turn = voice.begin_turn()
    turn.offer("Hello there. ")
    async with asyncio.timeout(2):
        while not markers:
            await asyncio.sleep(0)
    assert not gestures
    markers.pop(0)()
    assert gestures == [AvatarGesture.SALUDAR]
    voice._phrase_gesture("Next, let's review this.", turn)
    voice.stop()
    markers.pop(0)()
    assert gestures == [AvatarGesture.SALUDAR]
    await settled(voice)
    await voice.aclose()


async def test_speech_observer_failure_does_not_lose_text_or_storage(db, persona_dir):
    release = asyncio.Event()
    release.set()
    network = GateStream(release)
    client = httpx.AsyncClient(base_url="http://127.0.0.1:11434", transport=httpx.MockTransport(
        lambda req: httpx.Response(200, stream=network)))
    core = build_service(db, persona_dir, LocalProvider(client, "local-test"))
    class BrokenObserver:
        def offer(self, text): raise RuntimeError("output failed")
        def cancel(self): raise RuntimeError("output failed")
    try:
        reply = await core.handle("broken-output", "hola", now=NOW, on_speech=BrokenObserver())
        assert reply.persisted and reply.complete
        assert await session_turn_count(db, "broken-output") == 2
    finally:
        await client.aclose()
