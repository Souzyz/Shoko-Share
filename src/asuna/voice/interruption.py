"""Local speech detection for opt-in interruption; no transcription or storage."""
import asyncio
import importlib.util


class SpeechDetector:
    @staticmethod
    def available() -> bool:
        return importlib.util.find_spec("faster_whisper") is not None

    async def __call__(self, pcm: bytes) -> bool:
        return await asyncio.to_thread(self._detect, pcm)

    @staticmethod
    def _detect(pcm: bytes) -> bool:
        # Model is bundled with faster-whisper. No download, credentials or LLM.
        import numpy as np
        from faster_whisper.vad import get_vad_model

        audio = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
        audio = audio[:len(audio) // 512 * 512]
        if len(audio) < 4096:
            return False
        probabilities = get_vad_model()(audio)
        # Require sustained speech in the most recent 192 ms, not a single click.
        return bool(np.count_nonzero(probabilities[-6:] >= .8) >= 5)


class InterruptionListener:
    """One bounded worker and one second of ephemeral PCM per controller.

    Stop invalidates results, even if CPU inference already entered its thread.
    A new playback cannot launch another inference until that worker finishes.
    """
    def __init__(self, detected, failed, *, detector=None):
        self.detector = detector or SpeechDetector()
        self.detected = detected
        self.failed = failed
        self.active = False
        self.generation = 0
        self.buffer = bytearray()
        self.task = None

    def start(self):
        self.stop()
        self.active = True

    def feed(self, pcm: bytes):
        if not self.active:
            return
        self.buffer.extend(pcm[-32000:])
        del self.buffer[:-32000]
        if len(self.buffer) >= 16384 and (self.task is None or self.task.done()):
            self.task = asyncio.create_task(self._check(self.generation))

    async def _check(self, generation):
        try:
            while self.active and generation == self.generation:
                snapshot = bytes(self.buffer)
                speech = await self.detector(snapshot)
                if not self.active or generation != self.generation:
                    return
                if speech:
                    self.detected()
                    return
                await asyncio.sleep(.192)
        except Exception:
            if self.active and generation == self.generation:
                self.stop()
                self.failed()

    def stop(self):
        self.active = False
        self.generation += 1
        self.buffer.clear()

    async def aclose(self):
        self.stop()
        if self.task is not None:
            await self.task
