"""Fish REST streaming: one admitted answer, one request, bounded PCM.

No automatic retries (a timeout can still be billable). No redirects, proxy
environment, history, reference upload, telemetry or provider error bodies.
"""
from collections.abc import AsyncIterator
import asyncio
import logging
import ssl

import httpx

from asuna.config.voice import VoiceSettings
from asuna.voice.timing import WaitBudget

logger = logging.getLogger(__name__)

SAMPLE_RATE = 24000
PCM_BYTES_PER_SECOND = SAMPLE_RATE * 2  # signed little-endian int16, mono
ENDPOINT = "https://api.fish.audio/v1/tts"

_FAILURE_CODES = frozenset({
    "budget", "spend_limit", "budget_unavailable", "credential", "credit", "rate_limit",
    "provider", "audio_format", "audio_limit", "connect_timeout", "connection",
    "request_timeout", "first_audio_timeout", "stream_timeout", "network",
    "stream_interrupted",
})


def _network_failure(error: Exception, received_audio: bool) -> str:
    if isinstance(error, httpx.ConnectTimeout):
        return "connect_timeout"
    if isinstance(error, httpx.ConnectError):
        return "connection"
    if isinstance(error, (httpx.WriteTimeout, httpx.PoolTimeout)):
        return "request_timeout"
    if isinstance(error, (httpx.TimeoutException, TimeoutError)):
        return "stream_timeout" if received_audio else "first_audio_timeout"
    return "stream_interrupted" if received_audio else "network"


class VoiceError(Exception):
    """Only closed local codes, never request/response text or credentials."""
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


class FishSpeech:
    def __init__(self, settings: VoiceSettings, *, transport=None, allowance=None, charge=None):
        self.settings = settings
        self._allowance = allowance
        self._charge = charge
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(settings.request_timeout_s,
                                  connect=min(10, settings.request_timeout_s)),
            follow_redirects=False,
            trust_env=False, transport=transport,
            # Honor the OS trust store (Windows roots included), keeping both
            # chain and hostname verification; never work around TLS with False.
            verify=ssl.create_default_context(),
            limits=httpx.Limits(max_connections=1, max_keepalive_connections=1),
        )
        self._busy = False
        self._closed = False

    async def stream(self, text: str) -> AsyncIterator[bytes]:
        if self._closed or not self.settings.tts_configured:
            raise VoiceError("not_configured")
        if not isinstance(text, str) or not text.strip():
            raise VoiceError("empty")
        try:
            size = len(text.encode("utf-8", errors="strict"))
        except UnicodeError:
            raise VoiceError("invalid_text") from None
        if size > self.settings.max_text_bytes:
            raise VoiceError("text_limit")
        if self._busy:
            raise VoiceError("busy")
        self._busy = True
        remainder = b""
        total = 0
        response = None
        budget = WaitBudget(self.settings.request_timeout_s)
        loop = asyncio.get_running_loop()
        started = loop.time()
        first_audio_ms = None
        outcome = "cancelled"
        try:
            if self._allowance is not None:
                # Bounded SQLite operation off Qt; cancellation can conservatively
                # consume the allowance, but can never make a free paid request.
                await asyncio.to_thread(self._allowance.reserve, size)
            if self._charge is not None:
                await self._charge(size)
            request = self._client.build_request(
                "POST", ENDPOINT,
                headers={"Authorization": "Bearer " + self.settings.fish_api_key.get_secret_value(),
                         "model": self.settings.fish_model},
                json={"text": text, "reference_id": self.settings.fish_voice_id,
                      "format": "pcm", "sample_rate": SAMPLE_RATE,
                      "latency": self.settings.fish_latency, "normalize": True,
                      "chunk_length": self.settings.fish_chunk_length},
            )
            response = await budget.wait(self._client.send(request, stream=True))
            if response.status_code != 200:
                code = {401: "credential", 402: "credit", 429: "rate_limit"}.get(
                    response.status_code, "provider")
                raise VoiceError(code)
            content_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
            if content_type not in {"audio/pcm", "audio/raw", "application/octet-stream"}:
                raise VoiceError("audio_format")
            chunks = response.aiter_bytes(chunk_size=1024)
            while True:
                try:
                    # Only this await spends network time. No timeout scope is
                    # alive while the consumer plays the yielded PCM.
                    block = await budget.wait(anext(chunks), idle_s=(
                        self.settings.stream_idle_timeout_s if total else None))
                except StopAsyncIteration:
                    break
                if total == 0 and block.startswith((b"RIFF", b"ID3", b"OggS", b"fLaC")):
                    raise VoiceError("audio_format")
                total += len(block)
                if total > self.settings.max_audio_s * PCM_BYTES_PER_SECOND:
                    raise VoiceError("audio_limit")
                block = remainder + block
                aligned = len(block) - len(block) % 2
                if aligned:
                    if first_audio_ms is None:
                        first_audio_ms = round((loop.time() - started) * 1000)
                    yield block[:aligned]
                remainder = block[aligned:]
            if remainder or not total:
                raise VoiceError("audio_format")
            outcome = "complete"
        except (httpx.HTTPError, TimeoutError) as error:
            outcome = _network_failure(error, total > 0)
            raise VoiceError(outcome) from None
        except VoiceError as error:
            outcome = error.code if error.code in _FAILURE_CODES else "provider"
            raise
        except Exception:
            outcome = "provider"
            raise VoiceError(outcome) from None
        finally:
            try:
                if response is not None:
                    try:
                        await response.aclose()
                    except httpx.HTTPError:
                        logger.warning("voice.tts cleanup_failed")
            finally:
                self._busy = False
                level = logging.INFO if outcome in {"complete", "cancelled"} else logging.WARNING
                logger.log(level,
                           "voice.tts outcome=%s first_audio_ms=%s network_ms=%d elapsed_ms=%d received_bytes=%d",
                           outcome, first_audio_ms, round(budget.elapsed * 1000),
                           round((loop.time() - started) * 1000), total)

    async def aclose(self) -> None:
        self._closed = True
        await self._client.aclose()
