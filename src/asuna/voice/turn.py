"""Bounded per-turn speech queue. Text is ephemeral, never logged."""
import asyncio

from asuna.voice.text import spoken_text
from asuna.voice.latency import LatencyStage


class SpeechTurn:
    def __init__(self, owner, generation: int, *, latency=None):
        self.owner = owner
        self.generation = generation
        self.queue = asyncio.Queue()
        self.raw = ""
        self.text_bytes = 0
        self.segments = 0
        self.started = False
        self.cancelled = False
        self.finished = False
        self.gesture = None
        self.created_at = asyncio.get_running_loop().time()
        self.first_phrase_ms = None
        self.latency = latency

    def mark_first_content(self) -> None:
        if self.active and self.latency is not None:
            self.latency.mark(LatencyStage.FIRST_CONTENT, generation=self.generation)

    def __repr__(self):
        return "SpeechTurn()"

    @property
    def active(self):
        return not self.cancelled and self.generation == self.owner._generation

    def offer(self, text: str) -> None:
        if not self.active or self.finished:
            return
        if not text:
            return
        projected = spoken_text(text)
        size = len(projected.encode("utf-8"))
        settings = self.owner.settings
        if (self.text_bytes + size > settings.max_text_bytes or
                self.segments >= settings.max_speech_segments):
            self.cancel()
            self.owner.bar.status.setText("Se alcanzó el límite de voz del turno. El texto continúa.")
            return
        self.raw += text
        if not projected:
            return
        self.text_bytes += size
        self.segments += 1
        self.queue.put_nowait(projected)
        if not self.started:
            self.first_phrase_ms = round((asyncio.get_running_loop().time() - self.created_at) * 1000)
            self.started = True
            self.owner._launch(self.owner._speak_turn(self))

    def finish(self, text: str, gesture=None) -> None:
        if not self.active or self.finished:
            return
        self.gesture = gesture
        if text == self.raw.rstrip():
            tail = ""
        elif text.startswith(self.raw):
            tail = text[len(self.raw):]
        else:
            # The final guard replaced the response, or the model revised its
            # prefix. Already spoken audio cannot be withdrawn; never replay it.
            self.cancel()
            return
        self.offer(tail)
        self.finished = True
        self.queue.put_nowait(None)
        if not self.started:
            finish_latency = getattr(self.owner, "_finish_latency", None)
            if finish_latency is not None:
                finish_latency(self.latency, self.generation, "complete")

    def discard(self) -> None:
        self.cancelled = True
        self.raw = ""
        while not self.queue.empty():
            self.queue.get_nowait()
        self.queue.put_nowait(None)

    def cancel(self) -> None:
        self.discard()
        if self.generation == self.owner._generation:
            self.owner.stop()
