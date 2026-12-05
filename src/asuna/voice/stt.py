"""Cancelable, reusable CPU recognizer process; microphone PCM stays in RAM.

Killing a process really stops CTranslate2 inference; canceling to_thread does
not. Only one recording in flight, no queue and no result after cancellation.
"""
import asyncio
import base64
import json
import os
import sys

from asuna.config.voice import VoiceSettings
from asuna.voice.fish import VoiceError

MIC_RATE = 16000


class LocalTranscriber:
    def __init__(self, settings: VoiceSettings):
        self.settings = settings
        self._process = None
        self._busy = False
        self._closed = False
        self._start_lock = asyncio.Lock()

    async def prepare(self) -> None:
        """Load the local CPU worker during an explicitly started dictation.

        Does not send PCM or wait for model loading. The worker initializes its
        model before reading input, so first transcription can overlap loading
        with the user's recording. No preparation runs at application startup.
        """
        if self._closed:
            raise VoiceError("busy")
        path = self.settings.stt_model_path
        if path is None or not path.is_dir():
            raise VoiceError("stt_not_configured")
        async with self._start_lock:
            if self._closed:
                raise VoiceError("busy")
            if self._process is not None and self._process.returncode is None:
                return
            env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1",
                   "HF_HUB_OFFLINE": "1", "HF_HUB_DISABLE_TELEMETRY": "1"}
            env = {k: v for k, v in env.items() if not any(
                term in k.upper() for term in ("API_KEY", "TOKEN", "MASTER_KEY"))}
            # Keep ownership of a subprocess even when cancellation arrives
            # while Windows is creating it; an unobserved PID must not escape.
            spawn = asyncio.create_task(asyncio.create_subprocess_exec(
                sys.executable, "-u", "-m", "asuna.voice.stt_worker", str(path.resolve()),
                str(self.settings.stt_cpu_threads), stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                env=env, limit=65536,
                **({"creationflags": 0x08000000} if sys.platform == "win32" else {}),
            ))
            try:
                self._process = await asyncio.shield(spawn)
            except asyncio.CancelledError:
                process = await spawn
                if process.returncode is None:
                    try:
                        process.kill()
                    except ProcessLookupError:
                        pass
                    await process.wait()
                raise

    async def transcribe(self, pcm: bytes) -> str:
        if self._closed or self._busy:
            raise VoiceError("busy")
        path = self.settings.stt_model_path
        if path is None or not path.is_dir():
            raise VoiceError("stt_not_configured")
        if (not pcm or len(pcm) % 2 or
                len(pcm) > MIC_RATE * 2 * self.settings.max_recording_s):
            raise VoiceError("recording_limit")
        self._busy = True
        try:
            async with asyncio.timeout(self.settings.stt_timeout_s):
                await self.prepare()
                message = json.dumps({"pcm": base64.b64encode(pcm).decode("ascii"),
                                      "language": self.settings.stt_language}).encode() + b"\n"
                self._process.stdin.write(message)
                await self._process.stdin.drain()
                raw = await self._process.stdout.readline()
                value = json.loads(raw)
                if (not isinstance(value, dict) or set(value) != {"text"}
                        or not isinstance(value["text"], str) or len(value["text"]) > 8000):
                    raise VoiceError("stt_failed")
                return value["text"].strip()
        except asyncio.CancelledError:
            await self._terminate()
            raise
        except Exception:
            await self._terminate()
            raise VoiceError("stt_failed") from None
        finally:
            self._busy = False

    async def _terminate(self) -> None:
        async with self._start_lock:
            process, self._process = self._process, None
        if process is None or process.returncode is not None:
            return
        try:
            process.kill()  # owned recognizer only; no descendants are launched
        except ProcessLookupError:
            pass
        await process.wait()

    async def aclose(self) -> None:
        self._closed = True
        await self._terminate()
