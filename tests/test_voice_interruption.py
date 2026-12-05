import asyncio

import pytest
from PySide6.QtCore import Signal

from asuna.interfaces.desktop.voice import VoiceController
from asuna.voice.interruption import InterruptionListener, SpeechDetector
from asuna.config.voice import VoiceSettings
from asuna.interfaces.desktop.views.conversation import ConversationView
from test_voice_desktop import Mic, Player, TTS, STT, settled


async def until(predicate):
    async with asyncio.timeout(2):
        while not predicate():
            await asyncio.sleep(0)


class ListeningMic(Mic):
    pcm_ready = Signal(bytes)
    def start_monitoring(self): self.start()


@pytest.mark.parametrize("detected", [True, False])
async def test_real_controller_interrupts_only_on_speech_with_opt_in(qtbot, detected):
    view = ConversationView()
    qtbot.addWidget(view)
    view.show()
    async def detector(pcm):
        assert len(pcm) <= 32000
        return detected
    settings = VoiceSettings(fish_api_key="test", fish_voice_id="test")
    c = VoiceController(view, settings, tts=TTS(), stt=STT(),
                        microphone=ListeningMic(), player=Player(), detector=detector)
    c._session = "A"
    c.bar.speak.setChecked(True)
    c.bar.interrupt.setChecked(True)
    assert not c.mic.active  # checking the box is not permanent recording
    turn = c.begin_turn()
    turn.offer("Hello there. ")
    await until(lambda: c.mic.active)
    c.mic.pcm_ready.emit(b"\0" * 32000)
    await until(lambda: c._listener.task is not None)
    if detected:
        await until(lambda: turn.cancelled)
        turn.finish("Hello there. A late response.")
        await settled(c)
        assert c.tts.calls == ["Hello there."]
        assert not c.player.active and not c.mic.active
        assert c.view.input_text() == "" and c.stt.calls == 0
    else:
        await asyncio.sleep(.01)
        assert turn.active and c.player.active
        c.bar.interrupt.setChecked(False)
        assert turn.active and not c.mic.active
        turn.finish("Hello there.")
        await settled(c)
    await c.aclose()


async def test_late_detection_after_stop_cannot_interrupt_new_turn():
    entered, release = asyncio.Event(), asyncio.Event()
    detected, failed = [], []
    async def detector(pcm):
        entered.set()
        await release.wait()
        return True
    listener = InterruptionListener(lambda: detected.append(True), lambda: failed.append(True), detector=detector)
    listener.start()
    listener.feed(b"\0" * 64000)
    await entered.wait()
    old = listener.task
    listener.stop()
    assert listener.buffer == b""
    listener.start()
    listener.feed(b"\0" * 32000)
    assert listener.task is old  # at most one in-flight detector
    release.set()
    await old
    assert not detected and not failed
    await listener.aclose()


async def test_detector_failure_closes_listener_without_speech_event():
    calls = []
    async def broken(pcm): raise RuntimeError("private content")
    listener = InterruptionListener(lambda: calls.append("speech"), lambda: calls.append("error"), detector=broken)
    listener.start()
    listener.feed(b"\0" * 32000)
    await listener.task
    assert calls == ["error"] and not listener.active and not listener.buffer
    await listener.aclose()


async def test_bundled_silero_accepts_pcm_and_rejects_silence_without_download():
    pytest.importorskip("faster_whisper")
    assert not await SpeechDetector()(b"\0" * 32000)
