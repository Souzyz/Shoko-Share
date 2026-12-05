import asyncio
import json

import pytest

from asuna.config.voice import VoiceSettings
from asuna.voice.fish import VoiceError
from asuna.voice.stt import LocalTranscriber
from test_voice_desktop import voice, settled


class Process:
    def __init__(self):
        self.returncode = None
        self.stdin = self.stdout = self
        self.messages = []
        self.killed = False
    def write(self, message): self.messages.append(json.loads(message))
    async def drain(self): pass
    async def readline(self): return b'{"text":"Synthetic sentence."}\n'
    def kill(self): self.killed = True; self.returncode = -1
    async def wait(self): return self.returncode


async def test_prepare_starts_one_worker_without_audio_and_transcribe_reuses_it(tmp_path, monkeypatch):
    calls = []
    process = Process()
    async def spawn(*args, **kwargs):
        calls.append((args, kwargs))
        return process
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setenv("FICTIONAL_API_KEY", "never inherit")
    stt = LocalTranscriber(VoiceSettings(stt_model_path=tmp_path))
    await asyncio.gather(stt.prepare(), stt.prepare())
    assert len(calls) == 1 and process.messages == []
    assert calls[0][1]["env"]["HF_HUB_OFFLINE"] == "1"
    assert "FICTIONAL_API_KEY" not in calls[0][1]["env"]
    assert await stt.transcribe(b"\0\x10" * 1600) == "Synthetic sentence."
    assert len(calls) == 1 and len(process.messages) == 1
    await stt.aclose()
    assert process.killed


async def test_cancel_during_creation_reaps_the_late_owned_process(tmp_path, monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()
    process = Process()
    async def spawn(*args, **kwargs):
        entered.set()
        await release.wait()
        return process
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    stt = LocalTranscriber(VoiceSettings(stt_model_path=tmp_path))
    task = asyncio.create_task(stt.prepare())
    await entered.wait()
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done()
    release.set()
    with pytest.raises(asyncio.CancelledError): await task
    assert process.killed and stt._process is None
    await stt.aclose()


async def test_close_waits_for_creation_and_cannot_leave_worker_alive(tmp_path, monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()
    process = Process()
    async def spawn(*args, **kwargs):
        entered.set()
        await release.wait()
        return process
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    stt = LocalTranscriber(VoiceSettings(stt_model_path=tmp_path))
    preparation = asyncio.create_task(stt.prepare())
    await entered.wait()
    close = asyncio.create_task(stt.aclose())
    await asyncio.sleep(0)
    release.set()
    await asyncio.gather(preparation, close)
    assert process.killed and stt._process is None
    with pytest.raises(VoiceError, match="busy"): await stt.prepare()


async def test_real_controller_prepares_only_after_explicit_record_start(voice):
    prepared = []
    async def prepare(): prepared.append(True)
    voice.stt.prepare = prepare
    assert prepared == []
    voice.begin_recording()
    await settled(voice)
    assert prepared == [True] and voice._recording
    assert voice.stt.calls == 0  # no audio handed to recognition before release
    voice.end_recording()
    await settled(voice)
    assert voice.stt.calls == 1 and voice.view.input_text() == "Yes, please."
    await voice.aclose()


async def test_preparation_failure_does_not_discard_recording_or_block_transcription(voice):
    async def prepare(): raise VoiceError("stt_failed")
    voice.stt.prepare = prepare
    voice.begin_recording()
    await settled(voice)
    assert voice._recording
    voice.end_recording()
    await settled(voice)
    assert voice.view.input_text() == "Yes, please."
    await voice.aclose()
