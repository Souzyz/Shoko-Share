"""Voice deadlines follow I/O, not time spent playing yielded PCM.

Real FishSpeech and VoiceController, synthetic HTTP/audio only. Short budgets
via model_copy accelerate timeout cases; the slow-player regression uses the
minimum publicly configurable network budget (5 seconds).
"""
import asyncio
import logging

import httpx
import pytest

from asuna.config.voice import VoiceSettings
from asuna.interfaces.desktop.voice import MESSAGES
from asuna.voice.fish import FishSpeech, VoiceError
from test_voice_desktop import Player, settled, voice  # noqa: F401


PRIVATE = "fictional private answer, never log me"
PCM = b"\x10\0" * 2048


def settings(**changes):
    return VoiceSettings(fish_api_key="fictional-secret", fish_voice_id="fake-voice").model_copy(
        update=changes,
    )


class AudioStream(httpx.AsyncByteStream):
    def __init__(self, *, failure=None, first=True, hang=False):
        self.failure = failure
        self.first = first
        self.hang = hang
        self.closed = False
        self.entered = asyncio.Event()

    async def __aiter__(self):
        if self.first:
            yield PCM
        self.entered.set()
        if self.hang:
            await asyncio.Event().wait()
        if self.failure:
            raise self.failure("fictional-secret " + PRIVATE)

    async def aclose(self):
        self.closed = True


def speech_for(stream, config=None):
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(200, headers={"content-type": "audio/pcm"}, stream=stream)

    return FishSpeech(config or settings(), transport=httpx.MockTransport(handle)), requests


async def test_initial_http_wait_uses_the_configured_network_budget():
    speech, requests = speech_for(AudioStream(), settings(request_timeout_s=65))
    try:
        assert b"".join([c async for c in speech.stream(PRIVATE)]) == PCM
        request, = requests
        assert request.extensions["timeout"]["read"] == 65
        assert request.extensions["timeout"]["connect"] <= 65
    finally:
        await speech.aclose()


@pytest.mark.parametrize("slow", [False, True], ids=["fast-control", "player-longer-than-network-budget"])
async def test_real_controller_can_play_longer_than_network_wait_budget(voice, slow):
    class SlowPlayer(Player):
        async def write(self, pcm):
            if slow and not self.audio:
                # The deadline expires while the generator is suspended at
                # yield. There is NO network wait during this interval.
                await asyncio.sleep(5.15)
            await super().write(pcm)

    config = settings(request_timeout_s=5, max_audio_s=10)
    stream = AudioStream()
    speech, requests = speech_for(stream, config)
    voice.settings = config
    voice.tts = speech
    voice.player = SlowPlayer()
    voice.bar.speak.setChecked(True)
    try:
        voice.on_response(PRIVATE)
        await settled(voice)
        assert b"".join(voice.player.audio) == PCM
        assert "Preparando" not in voice.bar.status.text()
        assert stream.closed and not speech._busy
        assert len(requests) == 1
    finally:
        await voice.aclose()


@pytest.mark.parametrize("failure,first,code", [
    (httpx.ReadTimeout, False, "first_audio_timeout"),
    (httpx.ReadTimeout, True, "stream_timeout"),
    (httpx.ReadError, False, "network"),
    (httpx.ReadError, True, "stream_interrupted"),
    (httpx.RemoteProtocolError, True, "stream_interrupted"),
])
async def test_download_failures_have_distinct_codes_without_retry_or_private_logs(
    failure, first, code, caplog,
):
    stream = AudioStream(failure=failure, first=first)
    speech, requests = speech_for(stream)
    try:
        with caplog.at_level(logging.INFO, logger="asuna.voice.fish"):
            with pytest.raises(VoiceError, match="^" + code + "$"):
                _ = [c async for c in speech.stream(PRIVATE)]
        assert len(requests) == 1 and stream.closed and not speech._busy
        assert "outcome=" + code in caplog.text
        assert "network_ms=" in caplog.text and "first_audio_ms=" in caplog.text
        assert PRIVATE not in caplog.text and "fictional-secret" not in caplog.text
    finally:
        await speech.aclose()


@pytest.mark.parametrize("failure,code", [
    (httpx.ConnectTimeout, "connect_timeout"),
    (httpx.ConnectError, "connection"),
])
async def test_connection_failure_is_not_reported_as_audio_arriving_late(failure, code):
    calls = []

    def handle(request):
        calls.append(request)
        raise failure("private provider message")

    speech = FishSpeech(settings(), transport=httpx.MockTransport(handle))
    try:
        with pytest.raises(VoiceError, match="^" + code + "$"):
            _ = [c async for c in speech.stream(PRIVATE)]
        assert len(calls) == 1 and not speech._busy
    finally:
        await speech.aclose()


@pytest.mark.parametrize("first,code", [(False, "first_audio_timeout"), (True, "stream_timeout")])
async def test_real_deadline_expires_while_waiting_for_network_and_closes_response(first, code):
    stream = AudioStream(first=first, hang=True)
    speech, requests = speech_for(stream, settings(request_timeout_s=.06, stream_idle_timeout_s=.03))
    try:
        with pytest.raises(VoiceError, match="^" + code + "$"):
            _ = [c async for c in speech.stream(PRIVATE)]
        assert stream.entered.is_set() and stream.closed
        assert len(requests) == 1 and not speech._busy
    finally:
        await speech.aclose()


@pytest.mark.parametrize("code", [
    "connect_timeout", "connection", "first_audio_timeout", "stream_timeout",
    "stream_interrupted", "network",
])
async def test_failure_reason_reaches_visible_status_and_chat_draft_survives(voice, code):
    async def fail(text):
        raise VoiceError(code)
        yield

    voice.tts.stream = fail
    voice.view.set_draft("Fictional unsent draft")
    voice.bar.speak.setChecked(True)
    try:
        voice.on_response(PRIVATE)
        await settled(voice)
        assert voice.bar.status.text() == MESSAGES[code]
        assert voice.view.input_text() == "Fictional unsent draft"
        assert not voice.player.active
    finally:
        await voice.aclose()


@pytest.mark.parametrize("during", ["write", "drain"])
async def test_stuck_player_is_bounded_and_closes_the_http_stream(voice, during):
    class StuckPlayer(Player):
        async def write(self, pcm):
            if during == "write":
                await asyncio.Event().wait()
            await super().write(pcm)

        async def drain(self):
            if during == "drain":
                await asyncio.Event().wait()

    stream = AudioStream()
    speech, requests = speech_for(stream)
    voice.tts = speech
    voice.player = StuckPlayer()
    voice.settings = settings(playback_stall_timeout_s=.03, request_timeout_s=.04, max_audio_s=.04)
    voice.bar.speak.setChecked(True)
    try:
        voice.on_response(PRIVATE)
        await settled(voice)
        assert voice.bar.status.text() == MESSAGES["playback_timeout"]
        assert stream.closed and not speech._busy and not voice.player.active
        assert len(requests) == 1
    finally:
        await voice.aclose()


async def test_stop_during_playback_closes_download_before_the_next_turn(voice):
    class GatedPlayer(Player):
        entered = asyncio.Event()

        async def write(self, pcm):
            self.entered.set()
            await asyncio.Event().wait()

    stream = AudioStream()
    speech, _ = speech_for(stream)
    voice.tts = speech
    voice.player = GatedPlayer()
    voice.bar.speak.setChecked(True)
    try:
        voice.on_response(PRIVATE)
        await voice.player.entered.wait()
        voice.stop()
        await settled(voice)
        assert stream.closed and not speech._busy
        # Explicit user stop must not become an error notification.
        assert "tiempo" not in voice.bar.status.text()
    finally:
        await voice.aclose()


@pytest.mark.parametrize("budget_s,expected", [(.06, "stream_timeout"), (.3, "complete")])
async def test_small_network_waits_share_one_budget_instead_of_resetting_it(budget_s, expected):
    class Dripping(AudioStream):
        async def __aiter__(self):
            yield PCM
            for _ in range(3):
                await asyncio.sleep(.035)
                yield PCM

    stream = Dripping()
    speech, requests = speech_for(stream, settings(request_timeout_s=budget_s, stream_idle_timeout_s=.2))
    try:
        if expected == "complete":
            assert b"".join([c async for c in speech.stream(PRIVATE)]) == PCM * 4
        else:
            with pytest.raises(VoiceError, match="^stream_timeout$"):
                _ = [c async for c in speech.stream(PRIVATE)]
        assert len(requests) == 1 and stream.closed and not speech._busy
    finally:
        await speech.aclose()


async def test_success_records_latency_without_recording_answer_or_key(caplog):
    speech, _ = speech_for(AudioStream())
    try:
        with caplog.at_level(logging.INFO, logger="asuna.voice.fish"):
            _ = [c async for c in speech.stream(PRIVATE)]
        assert "outcome=complete" in caplog.text
        assert "first_audio_ms=None" not in caplog.text
        assert "received_bytes=4096" in caplog.text
        assert PRIVATE not in caplog.text and "fictional-secret" not in caplog.text
    finally:
        await speech.aclose()


async def test_stopping_a_turn_does_not_cancel_or_close_the_next_turns_voice(voice):
    class FirstWriteWaits(Player):
        def __init__(self):
            super().__init__()
            self.entered = asyncio.Event()
            self.first = True

        async def write(self, pcm):
            if self.first:
                self.first = False
                self.entered.set()
                await asyncio.Event().wait()
            await super().write(pcm)

    streams = []

    def handle(request):
        stream = AudioStream()
        streams.append(stream)
        return httpx.Response(200, headers={"content-type": "audio/pcm"}, stream=stream)

    speech = FishSpeech(settings(), transport=httpx.MockTransport(handle))
    voice.tts = speech
    voice.player = FirstWriteWaits()
    voice.bar.speak.setChecked(True)
    try:
        voice.on_response(PRIVATE)
        await voice.player.entered.wait()
        voice.on_response("A second fictional answer")
        await settled(voice)
        assert len(streams) == 2 and all(stream.closed for stream in streams)
        assert b"".join(voice.player.audio) == PCM and not speech._busy
    finally:
        await voice.aclose()
