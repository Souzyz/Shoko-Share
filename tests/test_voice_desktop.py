import asyncio
import inspect
from types import SimpleNamespace
from dataclasses import replace

import pytest
from PySide6.QtCore import QObject, Signal

from asuna.config.voice import VoiceSettings
from asuna.interfaces.desktop.voice import VoiceController
from asuna.interfaces.desktop.views.conversation import ConversationView
from asuna.interfaces.desktop.controllers.conversation import ConversationController
from asuna.voice.fish import VoiceError
from test_desktop_conversation_controller import FakeFacade, Tracker, reply, sess, FakeView


class Mic(QObject):
    limit_reached = Signal()
    failed = Signal()
    def __init__(self):
        super().__init__()
        self.active = False
    def start(self): self.active = True
    def discard(self): self.active = False
    def finish(self):
        self.active = False
        return b"\1\0" * 16000


class Player:
    def __init__(self):
        self.audio = []
        self.active = False
    def start(self): self.active = True
    def stop(self): self.active = False
    async def write(self, pcm): self.audio.append(pcm)
    async def drain(self): pass


class TTS:
    def __init__(self):
        self.calls = []
        self.closed = False
    async def stream(self, text):
        self.calls.append(text)
        yield b"\1\0" * 10
    async def aclose(self): self.closed = True


class STT:
    def __init__(self):
        self.calls = 0
        self.closed = False
        self.gate = None
        self.entered = asyncio.Event()
    async def transcribe(self, pcm):
        self.calls += 1
        self.entered.set()
        if self.gate is not None:
            await self.gate.wait()
        return "Yes, please."
    async def aclose(self): self.closed = True


@pytest.fixture
def voice(qtbot):
    view = ConversationView()
    qtbot.addWidget(view)
    view.show()
    settings = VoiceSettings(fish_api_key="fake-key", fish_voice_id="voice")
    c = VoiceController(view, settings, tts=TTS(), stt=STT(), microphone=Mic(), player=Player())
    c._session = "s1"
    c._can_send = True
    c._record_enabled()
    return c


async def settled(c):
    while c._tasks:
        await asyncio.gather(*tuple(c._tasks), return_exceptions=True)


async def test_boot_is_silent_and_transcript_is_only_editable_draft(voice):
    sent = []
    voice.view.send_requested.connect(sent.append)
    assert not voice.bar.speak.isChecked() and not voice.mic.active
    voice.begin_recording()
    assert voice.mic.active
    voice.end_recording()
    await settled(voice)
    assert voice.view.input_text() == "Yes, please."
    assert sent == [] and voice.tts.calls == []
    await voice.aclose()
    assert voice.stt.closed and voice.tts.closed


async def test_unchanged_history_never_calls_fish(voice):
    assert voice.tts.calls == []
    voice.on_response("Not opted in")
    assert not voice._tasks
    voice.bar.speak.setChecked(True)
    voice.on_response("**Hello**")
    await settled(voice)
    assert voice.tts.calls == ["Hello"] and len(voice.player.audio) == 1
    assert not voice.player.active
    await voice.aclose()


async def test_edit_while_transcribing_never_overwrites(voice):
    voice.stt.gate = asyncio.Event()
    voice.begin_recording(); voice.end_recording()
    await voice.stt.entered.wait()
    voice.view.set_draft("Typed meanwhile")
    voice.stt.gate.set()
    await settled(voice)
    assert voice.view.input_text() == "Typed meanwhile"
    await voice.aclose()


async def test_existing_draft_is_not_recorded_over(voice):
    voice.view.set_draft("Keep this")
    voice.begin_recording()
    assert not voice.mic.active and voice.view.input_text() == "Keep this"
    await voice.aclose()


async def test_stop_discards_recording_and_stale_recognition(voice):
    voice.stt.gate = asyncio.Event()
    voice.begin_recording(); voice.end_recording()
    await voice.stt.entered.wait()
    voice.stop()
    await settled(voice)
    assert voice.view.input_text() == "" and not voice.mic.active
    await voice.aclose()


async def test_limit_discards_audio_without_transcription(voice):
    voice.begin_recording()
    voice.mic.limit_reached.emit()
    voice.end_recording()
    assert not voice.mic.active and voice.stt.calls == 0
    await voice.aclose()


async def test_cancel_before_first_task_step_closes_owned_coroutine(voice):
    coroutine = voice._speak("Never sent", voice._generation)
    voice._launch(coroutine)
    voice.stop()  # deliberately no event loop turn between creation and cancel
    await settled(voice)
    assert inspect.getcoroutinestate(coroutine) == inspect.CORO_CLOSED
    assert voice.tts.calls == [] and not voice.player.active
    await voice.aclose()


async def test_missing_native_audio_keeps_chat_and_opens_no_client(qtbot, monkeypatch, tmp_path):
    from asuna.interfaces.desktop import voice as module
    view = ConversationView()
    qtbot.addWidget(view)
    view.set_draft("Keep typing")
    def unavailable():
        raise ImportError("missing native audio library")
    monkeypatch.setattr(module, "_audio_types", unavailable)
    def no_client(*args, **kwargs):
        pytest.fail("no client should be opened without an audio backend")
    monkeypatch.setattr(module, "FishSpeech", no_client)
    c = module.attach_voice(SimpleNamespace(conversation=view), VoiceSettings(), tmp_path)
    assert c.player is None and not c.bar.record.isEnabled()
    assert not c.bar.speak.isEnabled() and "texto" in c.bar.status.text()
    assert view.input_text() == "Keep typing"
    c.stop()
    await c.aclose()


async def test_audio_failure_does_not_send_or_modify_draft(voice):
    async def bad(text):
        raise VoiceError("credit")
        yield
    voice.tts.stream = bad
    voice.bar.speak.setChecked(True)
    voice.on_response("Already admitted")
    await settled(voice)
    assert "saldo" in voice.bar.status.text()
    assert not voice.player.active and voice.view.input_text() == ""
    await voice.aclose()


@pytest.mark.parametrize("complete,persisted,expected", [(True,True,1),(False,True,0),(False,False,0),(True,False,0)])
async def test_controller_only_presents_new_complete_persisted_reply(complete,persisted,expected):
    facade, view, tracker = FakeFacade(), FakeView(), Tracker()
    spoken = []
    view.present_admitted_response = spoken.append
    facade.send_replies = [reply("admitted", completa=complete, persistida=persisted)]
    c = ConversationController(facade, view, tracker.spawn)
    c.start()
    await asyncio.gather(*tracker.tasks)
    assert spoken == []
    assert c.send("Hi")
    await asyncio.gather(*tracker.tasks)
    assert spoken == ["admitted"] * expected
    await c.aclose()


async def test_session_changed_before_reply_never_speaks_other_session():
    facade, view, tracker = FakeFacade(), FakeView(), Tracker()
    facade.sessions = [sess("a"), sess("b")]
    facade.threads = {"a": [], "b": []}
    facade.send_gate = asyncio.Event()
    spoken = []
    view.present_admitted_response = spoken.append
    c = ConversationController(facade, view, tracker.spawn)
    c.start(); await asyncio.gather(*tracker.tasks)
    assert c.send("Hi")
    c.select_session("b")
    facade.send_gate.set()
    await asyncio.gather(*tracker.tasks)
    assert spoken == []
    await c.aclose()
