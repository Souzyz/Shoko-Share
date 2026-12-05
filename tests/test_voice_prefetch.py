import asyncio

import pytest

from test_voice_desktop import voice, settled  # noqa: F401


async def test_next_phrase_is_prepared_while_previous_audio_is_still_playing(voice):
    release, second_requested = asyncio.Event(), asyncio.Event()
    original_write = voice.player.write
    async def slow_player(pcm):
        await release.wait()
        await original_write(pcm)
    voice.player.write = slow_player
    closed, calls = [], []
    async def stream(text):
        calls.append(text)
        try:
            if len(calls) == 2:
                second_requested.set()
            yield b"\1\0" * 48000  # two seconds of actual PCM length per phrase
        finally:
            closed.append(text)
    voice.tts.stream = stream
    voice.bar.speak.setChecked(True)
    turn = voice.begin_turn()
    turn.offer("Vamos por partes. ")
    turn.offer("Después descansamos. ")
    try:
        await asyncio.wait_for(second_requested.wait(), .5)
        assert not voice.player.audio and len(calls) == 2
    finally:
        voice.stop()
        release.set()
        await settled(voice)
        await voice.aclose()
    assert len(closed) == 2
