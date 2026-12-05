"""Startup regressions run unchanged against the saved pre-change tree."""
import asyncio
import json

import httpx
import pytest

from asuna.config.voice import VoiceSettings
from asuna.voice.fish import FishSpeech


async def test_first_pcm_is_available_before_next_network_packet():
    release = asyncio.Event()
    entered = asyncio.Event()
    closed = []
    class Network(httpx.AsyncByteStream):
        async def __aiter__(self):
            entered.set()
            yield b"\1\0" * 512
            await release.wait()
            yield b"\2\0" * 2048
        async def aclose(self):
            closed.append(True)
    provider = FishSpeech(VoiceSettings(fish_api_key="fake", fish_voice_id="voice"),
        transport=httpx.MockTransport(lambda req: httpx.Response(
            200, headers={"content-type": "audio/pcm"}, stream=Network())))
    stream = provider.stream("A complete sentence.")
    first = asyncio.create_task(anext(stream))
    try:
        await entered.wait()
        done, _ = await asyncio.wait({first}, timeout=.1)
        assert first in done, "A playable 1024-byte packet must not wait for 4096 bytes"
        assert first.result() == b"\1\0" * 512
    finally:
        release.set()
        await asyncio.gather(first, return_exceptions=True)
        await stream.aclose()
        await provider.aclose()
    assert closed


async def test_fast_defaults_are_sent_in_actual_fish_request():
    requests = []
    def http(req):
        requests.append(json.loads(req.content))
        return httpx.Response(200, headers={"content-type": "audio/pcm"}, content=b"\1\0")
    provider = FishSpeech(VoiceSettings(fish_api_key="fake", fish_voice_id="voice"),
                          transport=httpx.MockTransport(http))
    try:
        assert b"".join([x async for x in provider.stream("Hello.")]) == b"\1\0"
        assert requests[0]["latency"] == "low"
        assert requests[0]["chunk_length"] == 100
    finally:
        await provider.aclose()


async def test_complete_packet_control_always_plays():
    provider = FishSpeech(VoiceSettings(fish_api_key="fake", fish_voice_id="voice"),
        transport=httpx.MockTransport(lambda req: httpx.Response(
            200, headers={"content-type": "audio/pcm"}, content=b"\1\0" * 2048)))
    try:
        assert b"".join([x async for x in provider.stream("Hello.")]) == b"\1\0" * 2048
    finally:
        await provider.aclose()
