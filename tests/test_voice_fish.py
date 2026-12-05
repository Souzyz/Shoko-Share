import asyncio
import json
import ssl

import httpx
import pytest
from pydantic import SecretStr, ValidationError

from asuna.config.voice import VoiceSettings
from asuna.voice.fish import FishSpeech, VoiceError, PCM_BYTES_PER_SECOND
from asuna.voice.text import spoken_text


def configured(**kw):
    return VoiceSettings(fish_api_key=SecretStr("fictional-secret"), fish_voice_id="voice-id", **kw)


class Stream(httpx.AsyncByteStream):
    def __init__(self, parts):
        self.parts = parts
        self.closed = False

    async def __aiter__(self):
        for part in self.parts:
            yield part

    async def aclose(self):
        self.closed = True


async def collect(provider, text="Hello"):
    return b"".join([c async for c in provider.stream(text)])


async def test_real_http_contract_and_odd_network_boundaries():
    stream = Stream([b"\1", b"\2\3", b"\4" * 8193])
    requests = []
    def handle(request):
        requests.append(request)
        return httpx.Response(200, headers={"content-type": "audio/pcm"}, stream=stream)
    p = FishSpeech(configured(), transport=httpx.MockTransport(handle))
    result = await collect(p)
    assert result == b"\1\2\3" + b"\4" * 8193
    assert stream.closed
    request, = requests
    assert str(request.url) == "https://api.fish.audio/v1/tts"
    assert request.headers["authorization"] == "Bearer fictional-secret"
    assert request.headers["model"] == "s2.1-pro"
    body = json.loads(request.content)
    assert body == {"text": "Hello", "reference_id": "voice-id", "format": "pcm",
                    "sample_rate": 24000, "latency": "low", "normalize": True, "chunk_length": 100}
    await p.aclose()


@pytest.mark.parametrize("status,code", [(401,"credential"),(402,"credit"),(429,"rate_limit"),
                                          (500,"provider"),(307,"provider")])
async def test_no_retry_redirect_or_error_body_leak(status, code):
    calls = []
    def handle(request):
        calls.append(request)
        return httpx.Response(status, headers={"location": "https://other.invalid"},
                              text="private provider error fictional-secret")
    p = FishSpeech(configured(), transport=httpx.MockTransport(handle))
    with pytest.raises(VoiceError) as err:
        await collect(p)
    assert str(err.value) == code and len(calls) == 1
    await p.aclose()


@pytest.mark.parametrize("content_type,data", [("application/json", b"{}"), ("audio/l16", b"12"),
                                               ("audio/pcm", b"1"), ("audio/pcm", b"")])
async def test_invalid_audio(content_type, data):
    p = FishSpeech(configured(), transport=httpx.MockTransport(
        lambda req: httpx.Response(200, headers={"content-type": content_type}, content=data)))
    with pytest.raises(VoiceError, match="audio_format"):
        await collect(p)
    await p.aclose()


async def test_limits_are_utf8_bytes_not_characters_and_fail_before_network():
    calls = []
    p = FishSpeech(configured(max_text_bytes=100), transport=httpx.MockTransport(lambda req: calls.append(req)))
    with pytest.raises(VoiceError, match="text_limit"):
        await collect(p, "é" * 51)
    assert calls == []
    await p.aclose()


async def test_cancellation_closes_response_and_releases_exclusion():
    entered = asyncio.Event()
    class Hanging(Stream):
        async def __aiter__(self):
            entered.set()
            await asyncio.Event().wait()
            yield b""
    stream = Hanging([])
    p = FishSpeech(configured(), transport=httpx.MockTransport(lambda req: httpx.Response(
        200, headers={"content-type": "audio/pcm"}, stream=stream)))
    task = asyncio.create_task(collect(p))
    await entered.wait()
    with pytest.raises(VoiceError, match="busy"):
        await collect(p)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert stream.closed and not p._busy
    await p.aclose()


async def test_audio_maximum_is_enforced():
    p = FishSpeech(configured(max_audio_s=10), transport=httpx.MockTransport(lambda req: httpx.Response(
        200, headers={"content-type": "audio/pcm"}, content=b"\0" * (PCM_BYTES_PER_SECOND * 10 + 2))))
    with pytest.raises(VoiceError, match="audio_limit"):
        await collect(p)
    await p.aclose()


async def test_missing_settings_never_send():
    p = FishSpeech(VoiceSettings(), transport=httpx.MockTransport(lambda req: pytest.fail("network")))
    with pytest.raises(VoiceError, match="not_configured"):
        await collect(p)
    await p.aclose()


def test_settings_secrets_not_in_repr_or_invalid_key_error():
    assert "fictional-secret" not in repr(configured())
    with pytest.raises(ValidationError) as error:
        configured(fish_model="s2.1-pro-free")
    assert "fictional-secret" not in str(error.value)
    with pytest.raises(ValidationError) as error:
        VoiceSettings(fish_api_key="private key\nsecret")
    assert "private key" not in str(error.value)


def test_spoken_projection_does_not_mutate_visual_or_speak_control_tokens():
    original = "**Hello** [link](https://example.org). $a^2$ <|speaker:1|> ```secret_code```"
    out = spoken_text(original)
    assert out == "Hello link. (See the formula in the chat.) (See the code in the chat.)"
    assert "**Hello**" in original


def test_normal_text_preserves_meaning_and_accents():
    assert spoken_text("I can help. 2 + 2 = 4. Café.") == "I can help. 2 + 2 = 4. Café."


def test_fish_uses_system_roots_without_disabling_tls(monkeypatch):
    from asuna.voice import fish
    seen = {}
    def client(**kwargs):
        seen.update(kwargs)
        return object()
    monkeypatch.setattr(fish.httpx, "AsyncClient", client)
    fish.FishSpeech(VoiceSettings())
    context = seen.get("verify", True)
    assert isinstance(context, ssl.SSLContext)
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True
    assert seen["trust_env"] is False and seen["follow_redirects"] is False
