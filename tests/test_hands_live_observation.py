"""The visible grant reaches conversation; revocation wins in-flight work."""
import asyncio
from dataclasses import replace

import pytest

from asuna.core.context_assembler import REFERENCE_DATA_OPEN, REFERENCE_DATA_CLOSE
from asuna.hands.models import Capture, TaskIntent, TaskSpec
from test_hands_conversation import compose, db, persona_dir, NOW  # noqa: F401


async def setup(service, desktop):
    await desktop.launch("unknown-design-app.exe")
    target = (await desktop.windows())[0]
    desktop.calls.clear()
    reads = []

    async def read(frame):
        reads.append(frame.png)
        return {"regions": [{"text": "Plan ficticio: taller el jueves"}]}

    service.ports.screen_text = read
    service.observation.interval = 3600
    ready = asyncio.Event()
    unsubscribe = service.observation.subscribe(lambda state: ready.set() if state.updated_at else None)
    service.observation.start("s1", target)
    await asyncio.wait_for(ready.wait(), 2)
    unsubscribe()
    return target, reads


async def test_active_observation_reaches_normal_chat_but_not_system_or_history(db, persona_dir):
    chat, provider, service, desktop = compose(db, persona_dir)
    try:
        target, reads = await setup(service, desktop)
        reply = await chat.handle("s1", "¿Qué opinas?", now=NOW)
        assert reply.llm_called and reply.context_stats.screen_reference_chars > 0
        request = provider.captured_requests[-1]
        assert "Plan ficticio" not in request.system
        reference = next(m.content for m in request.messages if "Plan ficticio" in m.content)
        assert reference.startswith(REFERENCE_DATA_OPEN) and reference.endswith(REFERENCE_DATA_CLOSE)
        assert "partial" in reference and "image_interpretation" in reference
        assert request.messages[-1].content == "¿Qué opinas?"
        assert desktop.calls == []  # The unknown app was read, never operated.
        assert len(reads) == 1
        assert await service.pending("s1") is None
        state = await chat._session.load("s1")
        assert "Plan ficticio" not in str(state)
    finally:
        await service.aclose()


async def test_other_session_and_revoked_mode_receive_no_screen_context(db, persona_dir):
    chat, provider, service, desktop = compose(db, persona_dir)
    try:
        await setup(service, desktop)
        assert service.observation.reference("other") is None
        service.observation.stop()
        assert service.observation._frame is None
        reply = await chat.handle("s1", "Hola", now=NOW)
        assert reply.context_stats.screen_reference_chars == 0
        assert all("Plan ficticio" not in m.content for m in provider.captured_requests[-1].messages)
    finally:
        await service.aclose()


@pytest.mark.parametrize("reading_seconds,has_reference", [(11.0, False), (2.0, True)])
async def test_screen_age_includes_capture_and_ocr_time(db, persona_dir, reading_seconds, has_reference):
    chat, provider, service, desktop = compose(db, persona_dir)
    now = [100.0]
    try:
        target, reads = await setup(service, desktop)
        service.observation.clock = lambda: now[0]
        service.observation._digest = None

        async def slow_read(frame):
            now[0] += reading_seconds
            return {"regions": [{"text": "Texto que era visible al capturar"}]}

        service.ports.screen_text = slow_read
        await service.observation.refresh()
        reply = await chat.handle("s1", "¿Qué opinas?", now=NOW)
        assert (reply.context_stats.screen_reference_chars > 0) is has_reference
        assert service.observation.state.updated_at == 100.0
        assert ("anterior" in service.observation.state.status) is not has_reference
    finally:
        await service.aclose()


async def test_chat_stop_revokes_without_calling_model(db, persona_dir):
    chat, provider, service, desktop = compose(db, persona_dir)
    try:
        await setup(service, desktop)
        reply = await chat.handle("s1", "Deja de mirar mi pantalla", now=NOW)
        assert not service.observation.state.active
        assert not provider.call_count and "observ" in reply.text
        assert desktop.calls == []
    finally:
        await service.aclose()


async def test_visual_question_uses_fresh_selected_window_without_new_task(db, persona_dir):
    chat, provider, service, desktop = compose(db, persona_dir)
    try:
        target, reads = await setup(service, desktop)
        seen = []

        async def capture(**kw):
            return Capture("new", target.hwnd, target.rect, b"changed-image", 640, 420)

        async def describe(frame):
            seen.append(frame)
            return "La imagen contiene un círculo azul."

        desktop.capture = capture
        service.ports.describe_vision = describe
        reply = await chat.handle("s1", "Mira mi pantalla", now=NOW)
        assert "círculo azul" in reply.text and reply.hands_task_id is None
        assert seen[0].png == b"changed-image" and seen[0].hwnd == target.hwnd
        assert seen[0].question == "Mira mi pantalla"
        assert await service.pending("s1") is None and not provider.call_count
        assert desktop.calls == []
    finally:
        await service.aclose()


async def test_stop_during_vision_discards_late_result(db, persona_dir):
    chat, provider, service, desktop = compose(db, persona_dir)
    gate = asyncio.Event()
    entered = asyncio.Event()
    try:
        await setup(service, desktop)

        async def describe(frame):
            entered.set()
            try:
                await gate.wait()
            except asyncio.CancelledError:
                await gate.wait()  # uncooperative provider still cannot publish
            return "STALE_PRIVATE_RESULT"

        service.ports.describe_vision = describe
        turn = asyncio.create_task(chat.handle("s1", "Mira mi pantalla", now=NOW))
        await asyncio.wait_for(entered.wait(), 2)
        service.observation.stop()
        gate.set()
        reply = await asyncio.wait_for(turn, 2)
        assert "STALE_PRIVATE_RESULT" not in reply.text
        assert service.observation.reference("s1") is None
        assert service.observation._frame is None
    finally:
        gate.set()
        await service.aclose()


@pytest.mark.parametrize("change", ["pid", "minimized", "protected", "gone"])
async def test_target_loss_stops_without_reading_other_windows(db, persona_dir, change):
    chat, provider, service, desktop = compose(db, persona_dir)
    try:
        target, reads = await setup(service, desktop)
        if change == "gone":
            desktop.wins.clear()
        else:
            desktop.wins[target.hwnd].info = replace(target, **{change: target.pid + 1 if change == "pid" else True})
        # Same production loop, no alternative foreground-window fallback.
        await service.observation._run(service.observation.generation)
        assert not service.observation.state.active and service.observation._frame is None
        assert len(reads) == 1 and not desktop.calls
    finally:
        await service.aclose()


async def test_unchanged_frames_skip_ocr_changed_frames_refresh_and_expire(db, persona_dir):
    chat, provider, service, desktop = compose(db, persona_dir)
    try:
        target, reads = await setup(service, desktop)
        await service.observation.refresh()
        assert len(reads) == 1
        async def capture(**kw):
            return Capture("new", target.hwnd, target.rect, b"new", 640, 420)
        desktop.capture = capture
        await service.observation.refresh()
        assert len(reads) == 2
        service.observation.clock = lambda: service.observation.state.updated_at + 11
        assert service.observation.reference("s1") is None
    finally:
        await service.aclose()


async def test_picker_filters_protected_apps_and_enumerating_does_not_capture(db, persona_dir):
    chat, provider, service, desktop = compose(db, persona_dir)
    try:
        await desktop.launch("bitwarden.exe")
        await desktop.launch("unknown-editor.exe")
        choices = await service.observation.choices()
        assert [w.process for w in choices] == ["unknown-editor.exe"]
        assert not service.observation.state.active and service.observation._frame is None
    finally:
        await service.aclose()


async def test_observation_grant_never_matches_mutations_or_another_app(db, persona_dir):
    chat, provider, service, desktop = compose(db, persona_dir)
    try:
        await setup(service, desktop)
        for intent, params in [(TaskIntent.ARRANGE_WINDOWS, {"reference": "last_window"}),
                               (TaskIntent.OBSERVE_WINDOW, {"app": "spotify"}),
                               (TaskIntent.OBSERVE_WINDOW, {"reference": "other_window"})]:
            assert not service.observation.matches("s1", TaskSpec(goal="request", intents=(intent,), params=(params,)))
        proposal = await chat.handle("s1", "Abre el bloc de notas", now=NOW)
        assert proposal.hands_task_id and await service.pending("s1") is not None
        assert desktop.calls == []
    finally:
        await service.aclose()


async def test_natural_visual_followup_uses_live_window_and_keeps_pixels_local(db, persona_dir):
    from asuna.llm.providers.fake import FakeProvider
    from test_hands_understanding import answer
    provider = FakeProvider(script=[answer({"intent": "read_file", "reference": "last_image"})],
                            capture_requests=True)
    chat, _, service, desktop = compose(db, persona_dir, provider=provider, with_planner=True)
    try:
        await setup(service, desktop)
        frames = []
        async def describe(frame):
            frames.append(frame)
            return "El mensaje visible dice que la conexión falló."
        service.ports.describe_vision = describe
        reply = await chat.handle("s1", "¿Qué está mal en esa imagen?", now=NOW)
        assert "conexión" in reply.text and reply.hands_task_id is None
        assert frames and frames[0].question == "¿Qué está mal en esa imagen?"
        assert "live_window" in provider.captured_requests[0].messages[0].content
        assert all(not msg.images for req in provider.captured_requests for msg in req.messages)
    finally:
        await service.aclose()


async def test_revoked_capture_cannot_repopulate_context_after_await(db, persona_dir):
    chat, provider, service, desktop = compose(db, persona_dir)
    entered, gate = asyncio.Event(), asyncio.Event()
    try:
        target, reads = await setup(service, desktop)
        async def capture(**kw):
            entered.set()
            await gate.wait()
            return Capture("late", target.hwnd, target.rect, b"late pixels", 640, 420)
        desktop.capture = capture
        pending = asyncio.create_task(service.observation.refresh())
        await asyncio.wait_for(entered.wait(), 1)
        service.observation.stop()
        gate.set()
        assert await pending is False
        assert len(reads) == 1 and service.observation.reference("s1") is None
        assert service.observation._frame is None and not service.observation.state.active
    finally:
        gate.set()
        await service.aclose()


async def test_y_ahora_preserves_only_the_prior_visual_question(db, persona_dir):
    chat, provider, service, desktop = compose(db, persona_dir)
    try:
        await setup(service, desktop)
        questions = []
        async def describe(frame):
            questions.append(frame.question)
            return "El contraste de las letras es bajo."
        service.ports.describe_vision = describe
        await service.observation.answer("s1", "¿Cómo mejorarías el contraste de las letras?")
        await service.observation.answer("s1", "¿Y ahora?")
        assert questions[0] == questions[1]
        assert desktop.calls == []
        service.observation.stop()
        assert not service.observation._question
    finally:
        await service.aclose()


@pytest.mark.parametrize("failure", ["timeout", "provider", "empty"])
async def test_visual_retry_keeps_latest_question_after_failed_interpretation(db, persona_dir, failure):
    from asuna.llm.providers.base import LLMProviderError, LLMTimeoutError
    chat, provider, service, desktop = compose(db, persona_dir)
    questions = []
    try:
        target, _ = await setup(service, desktop)
        async def describe(frame):
            questions.append(frame.question)
            if len(questions) == 2:
                if failure == "empty":
                    return None
                error = LLMTimeoutError if failure == "timeout" else LLMProviderError
                raise error("PRIVATE_PROVIDER_DETAIL")
            return "El título está a la izquierda."
        service.ports.describe_vision = describe
        await service.observation.answer("s1", "¿Dónde está el título?")
        # This new request must replace the old question even if vision fails.
        await service.observation.answer("s1", "¿Qué separación tienen los elementos?")
        recovered = await service.observation.answer("s1", "¿Y ahora?")
        assert questions == ["¿Dónde está el título?", "¿Qué separación tienen los elementos?",
                             "¿Qué separación tienen los elementos?"]
        assert recovered == "El título está a la izquierda."
        assert service.observation.target.hwnd == target.hwnd
        assert not provider.call_count and not desktop.calls
    finally:
        await service.aclose()


@pytest.mark.parametrize("failure", ["timeout", "provider"])
async def test_visual_failure_in_chat_can_retry_without_reselecting_window(db, persona_dir, failure):
    from asuna.llm.providers.base import LLMProviderError, LLMTimeoutError
    chat, provider, service, desktop = compose(db, persona_dir)
    frames = []
    try:
        target, _ = await setup(service, desktop)
        async def describe(frame):
            frames.append(frame)
            if len(frames) == 1:
                error = LLMTimeoutError if failure == "timeout" else LLMProviderError
                raise error("PRIVATE_PROVIDER_DETAIL")
            return "La imagen contiene un círculo azul."
        service.ports.describe_vision = describe
        reply = await chat.handle("s1", "Mira mi pantalla", now=NOW)
        assert "PRIVATE_PROVIDER_DETAIL" not in reply.text
        assert "elegirla de nuevo" not in reply.text
        assert "modelo" in reply.text
        if failure == "timeout":
            assert "tardó demasiado" in reply.text
        assert service.observation.state.active
        assert "Interpretando" not in service.observation.state.status
        assert service.observation.reference("s1") is not None
        recovered = await chat.handle("s1", "Mira mi pantalla", now=NOW)
        assert "círculo azul" in recovered.text
        assert len(frames) == 2 and all(f.hwnd == target.hwnd for f in frames)
        assert not provider.call_count and not desktop.calls
        assert await service.pending("s1") is None
    finally:
        await service.aclose()


def _pause_holds(service, target):
    obs = service.observation
    assert obs.state.active and "pausa" in obs.state.status
    assert obs.target.hwnd == target.hwnd  # The selected window survives the pause.
    assert obs._frame is None and obs._digest is None and not obs._text
    assert obs.reference("s1") is None


@pytest.mark.parametrize("stage", ["capture", "ocr"])
@pytest.mark.parametrize("task_starts", [True, False])
async def test_task_accepted_during_refresh_discards_late_frame(db, persona_dir, monkeypatch,
                                                                stage, task_starts):
    chat, provider, service, desktop = compose(db, persona_dir)
    entered, gate = asyncio.Event(), asyncio.Event()
    busy = [False]
    try:
        target, reads = await setup(service, desktop)
        monkeypatch.setattr(service, "active_task_id", lambda: "task" if busy[0] else None)

        async def capture(**kw):
            if stage == "capture":
                entered.set()
                await gate.wait()
            return Capture("late", target.hwnd, target.rect, b"late pixels", 640, 420)

        async def read(frame):
            if stage == "ocr":
                entered.set()
                await gate.wait()
            return {"regions": [{"text": "Texto tardío visible"}]}

        desktop.capture, service.ports.screen_text = capture, read
        pending = asyncio.create_task(service.observation.refresh())
        await asyncio.wait_for(entered.wait(), 1)
        busy[0] = task_starts  # Manos becomes active while the await is pending.
        gate.set()
        assert await asyncio.wait_for(pending, 2) is not task_starts
        if task_starts:
            _pause_holds(service, target)
        else:
            assert service.observation._frame.png == b"late pixels"
            assert "Texto tardío visible" in service.observation.reference("s1")
        assert desktop.calls == []
    finally:
        gate.set()
        await service.aclose()


@pytest.mark.parametrize("task_starts", [True, False])
async def test_task_accepted_during_answer_capture_never_reaches_vision(db, persona_dir, monkeypatch,
                                                                        task_starts):
    chat, provider, service, desktop = compose(db, persona_dir)
    entered, gate = asyncio.Event(), asyncio.Event()
    busy, seen = [False], []
    try:
        target, _ = await setup(service, desktop)
        monkeypatch.setattr(service, "active_task_id", lambda: "task" if busy[0] else None)

        async def capture(**kw):
            entered.set()
            await gate.wait()
            return Capture("late", target.hwnd, target.rect, b"late pixels", 640, 420)

        async def describe(frame):
            seen.append(frame)
            return "La imagen contiene un círculo azul."

        desktop.capture, service.ports.describe_vision = capture, describe
        pending = asyncio.create_task(service.observation.answer("s1", "¿Qué ves?"))
        await asyncio.wait_for(entered.wait(), 1)
        busy[0] = task_starts
        gate.set()
        reply = await asyncio.wait_for(pending, 2)
        if task_starts:
            assert seen == [] and "pausa" in reply
            _pause_holds(service, target)
        else:
            assert "círculo azul" in reply and seen[0].png == b"late pixels"
    finally:
        gate.set()
        await service.aclose()


@pytest.mark.parametrize("path", ["refresh", "answer"])
@pytest.mark.parametrize("task_starts", [True, False])
async def test_real_task_accepted_through_chat_during_capture_discards_frame(db, persona_dir,
                                                                             path, task_starts):
    chat, provider, service, desktop = compose(db, persona_dir)
    entered, gate = asyncio.Event(), asyncio.Event()
    seen, pending = [], None
    try:
        target, reads = await setup(service, desktop)
        original = desktop.capture

        async def capture(**kw):
            if kw.get("hwnd") != target.hwnd:
                return await original(**kw)
            entered.set()
            await gate.wait()
            return Capture("late", target.hwnd, target.rect, b"late pixels", 640, 420)

        async def describe(frame):
            seen.append(frame)
            return "La imagen contiene un círculo azul."

        desktop.capture, service.ports.describe_vision = capture, describe
        pending = asyncio.create_task(service.observation.refresh() if path == "refresh"
                                      else service.observation.answer("s1", "¿Qué ves?"))
        await asyncio.wait_for(entered.wait(), 2)
        if task_starts:
            desktop.type_gate = asyncio.Event()  # Keeps the real Manos task active.
            proposal = await chat.handle("s1", "Abre la aplicación de prueba y escribe «Hola, Shoko»", now=NOW)
            accepted = await chat.handle("s1", "sí", now=NOW)
            assert proposal.hands_task_id and accepted.hands_task_id == proposal.hands_task_id
            assert service.active_task_id() is not None
        gate.set()
        result = await asyncio.wait_for(pending, 2)
        if task_starts:
            assert seen == [] and len(reads) == 1  # Late frame discarded before OCR.
            if path == "refresh":
                assert result is False
            else:
                assert "pausa" in result
            _pause_holds(service, target)
        else:
            assert len(reads) == 2 and service.observation._frame.png == b"late pixels"
            if path == "refresh":
                assert result is True and "Plan ficticio" in service.observation.reference("s1")
            else:
                assert "círculo azul" in result and seen[0].png == b"late pixels"
    finally:
        gate.set()
        if getattr(desktop, "type_gate", None) is not None:
            desktop.type_gate.set()
        if pending is not None and not pending.done():
            pending.cancel()
        if pending is not None:
            await asyncio.gather(pending, return_exceptions=True)
        await service.aclose()


async def test_task_started_by_listener_before_describe_never_reaches_vision(db, persona_dir, monkeypatch):
    chat, provider, service, desktop = compose(db, persona_dir)
    busy, seen = [False], []
    try:
        target, _ = await setup(service, desktop)
        monkeypatch.setattr(service, "active_task_id", lambda: "task" if busy[0] else None)

        def listener(state):
            if state.status == "Interpretando tu pregunta…":
                busy[0] = True  # Synchronous effect right before vision dispatch.

        async def describe(frame):
            seen.append(frame)
            return "SHOULD_NOT_BE_SEEN"

        service.ports.describe_vision = describe
        unsubscribe = service.observation.subscribe(listener)
        reply = await service.observation.answer("s1", "¿Qué ves?")
        unsubscribe()
        assert seen == [] and "SHOULD_NOT_BE_SEEN" not in reply and "pausa" in reply
        _pause_holds(service, target)
    finally:
        await service.aclose()


async def test_running_task_pauses_observation_and_clears_latest_frame(db, persona_dir, monkeypatch):
    chat, provider, service, desktop = compose(db, persona_dir)
    try:
        await setup(service, desktop)
        monkeypatch.setattr(service, "active_task_id", lambda: "active-task")
        assert await service.observation.refresh() is False
        assert service.observation.state.active and "pausa" in service.observation.state.status
        assert service.observation._frame is None and service.observation.reference("s1") is None
    finally:
        await service.aclose()
