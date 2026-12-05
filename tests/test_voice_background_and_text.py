"""Playback survives presentation changes; capture and conversation limits remain."""
import asyncio
from dataclasses import replace

import pytest
from PySide6.QtCore import QCoreApplication, QEvent

from asuna.core.scope_guard import ScopeGuard
from asuna.core.speech import SpeechAdmission
from asuna.interfaces.desktop.controllers.conversation import ConversationSnapshot, ConversationState
from asuna.voice.text import spoken_text
from test_voice_desktop import voice, settled


async def until(predicate):
    async with asyncio.timeout(2):
        while not predicate():
            await asyncio.sleep(0)


def presentation_change(view, kind):
    if kind == "deactivate":
        QCoreApplication.sendEvent(view, QEvent(QEvent.Type.WindowDeactivate))
    elif kind == "hide":
        view.hide()
    elif kind == "minimize":
        view.showMinimized()
        QCoreApplication.processEvents()
    elif kind == "avatar_removed":
        view.set_companion_visible(False)


@pytest.mark.parametrize("kind", ["unchanged", "deactivate", "hide", "minimize", "avatar_removed"])
@pytest.mark.parametrize("streamed", [False, True])
async def test_current_audio_continues_across_presentation_changes(voice, kind, streamed):
    gate = asyncio.Event()
    closed = []
    async def stream(text):
        voice.tts.calls.append(text)
        try:
            yield b"\1\0" * 10
            await gate.wait()
            yield b"\2\0" * 10
        finally:
            closed.append(True)
    voice.tts.stream = stream
    voice.bar.speak.setChecked(True)
    turn = voice.begin_turn() if streamed else None
    if turn:
        turn.offer("A current response. ")
        turn.finish("A current response.")
    else:
        voice.on_response("A current response.")
    try:
        await until(lambda: len(voice.player.audio) == 1)
        generation = voice._generation
        presentation_change(voice.view, kind)
        await asyncio.sleep(0)
        assert voice._generation == generation
        assert voice.player.active and not closed
        gate.set()
        await settled(voice)
        assert voice.player.audio == [b"\1\0" * 10, b"\2\0" * 10]
        assert closed == [True] and not voice.player.active
    finally:
        gate.set()
        await voice.aclose()


@pytest.mark.parametrize("kind", ["deactivate", "hide"])
async def test_held_microphone_is_still_discarded_on_leaving(voice, kind):
    voice.begin_recording()
    assert voice.mic.active
    presentation_change(voice.view, kind)
    voice.end_recording()
    await settled(voice)
    assert not voice.mic.active and voice.stt.calls == 0
    assert voice.view.input_text() == ""
    await voice.aclose()


@pytest.mark.parametrize("ending", ["session", "closing", "stop"])
async def test_background_playback_still_stops_at_real_boundaries(voice, ending):
    voice.bar.speak.setChecked(True)
    snapshot = ConversationSnapshot(estado=ConversationState.READY, sesiones=(), session_activa="s1",
        turnos=(), confirmacion=None, disponibilidad="local", puede_enviar=True, pensando=False, aviso=None)
    voice.view.render(snapshot)
    turn = voice.begin_turn()
    turn.offer("An admitted response. ")
    await until(lambda: bool(voice.player.audio))
    if ending == "session":
        voice.view.render(replace(snapshot, session_activa="s2"))
    elif ending == "closing":
        voice.view.render(replace(snapshot, estado=ConversationState.CLOSING, puede_enviar=False))
    else:
        voice.stop()
    assert turn.cancelled
    turn.finish("An admitted response. Never read this.")
    await settled(voice)
    assert voice.tts.calls == ["An admitted response."] and not voice.player.active
    await voice.aclose()


@pytest.mark.parametrize("original,expected", [
    ("*Of course.*", "Of course."),
    ("***Obviously.***", "Obviously."),
    (r"\*A fictional aside\*", "A fictional aside"),
    ("*First sentence. ", "First sentence."),
    ("Second sentence.*", "Second sentence."),
    ("* First item\n* Second item", "First item Second item"),
    ("2 * 3 = 6.", "2 times 3 = 6."),
    ("Keep café and file_name.", "Keep café and file_name."),
])
def test_spoken_projection_removes_asterisks_without_changing_visual_text(original, expected):
    untouched = original
    assert spoken_text(original) == expected
    assert original == untouched


@pytest.mark.parametrize("streamed", [False, True])
async def test_real_voice_routes_send_clean_text_to_provider(voice, streamed):
    text = "*Hello there. Take it easy.*"
    voice.bar.speak.setChecked(True)
    if streamed:
        turn = voice.begin_turn()
        admission = SpeechAdmission(turn, ScopeGuard())
        for part in ["*Hel", "lo there. ", "Take it easy.", "*"]:
            admission.push(part)
        turn.finish(text)
    else:
        voice.on_response(text)
    await settled(voice)
    assert " ".join(voice.tts.calls) == "Hello there. Take it easy."
    assert all("*" not in call for call in voice.tts.calls)
    assert text == "*Hello there. Take it easy.*"
    await voice.aclose()
