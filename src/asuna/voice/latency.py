"""Content-free, monotonic timing of one spoken reply and its optional dictation.

Device progress is a software observation, not proof of physical audible sound.
The editable-dictation pause is reported separately from system waiting time.
This module does not inspect messages, open devices, log, or persist anything.
"""
from collections.abc import Callable
from enum import StrEnum
from time import perf_counter_ns
from uuid import uuid4


class LatencyStage(StrEnum):
    RECORDING_END = "recording_end"
    STT_READY = "stt_ready"
    SENT = "sent"
    FIRST_CONTENT = "first_content"
    FIRST_PCM = "first_pcm"
    OUTPUT_PROGRESS = "output_progress"


class LatencyOutcome(StrEnum):
    ACTIVE = "active"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    FAILED = "failed"
    NO_AUDIO = "no_audio"
    OUTPUT_UNOBSERVED = "output_unobserved"


_ORDER = {stage: index for index, stage in enumerate(LatencyStage)}
_REQUIRES = {
    LatencyStage.STT_READY: LatencyStage.RECORDING_END,
    LatencyStage.FIRST_CONTENT: LatencyStage.SENT,
    LatencyStage.FIRST_PCM: LatencyStage.SENT,
    LatencyStage.OUTPUT_PROGRESS: LatencyStage.FIRST_PCM,
}


class VoiceLatencyTrace:
    """One first-observation record, owned by a controller generation.

    All callbacks must supply the generation captured when they were created.
    Invalid, duplicate, late, and out-of-order observations are harmless no-ops.
    A dictation trace can transfer to the reply's new generation before SENT;
    late callbacks carrying its former generation are then rejected.

    FIRST_CONTENT is optional for a buffered/model-free response. Never stamp
    it on receipt of an empty transport frame or substitute response completion.
    RECORDING_END means push-to-talk release, not detected acoustic speech end.
    """

    def __init__(self, generation: int, *, origin: str = "typed",
                 clock_ns: Callable[[], int] = perf_counter_ns):
        if type(generation) is not int or generation < 0:
            raise ValueError("Invalid voice generation")
        if origin not in {"typed", "dictation", "response_only"}:
            raise ValueError("Invalid voice input origin")
        self._clock_ns = clock_ns
        created = self._read_clock()
        if created is None:
            raise ValueError("Invalid monotonic voice clock")
        self._created = created
        self._last = created
        self._closed_at: int | None = None
        self._generation = generation
        self._origin = origin
        self._trace_id = uuid4().hex
        self._outcome = LatencyOutcome.ACTIVE
        self._marks: dict[LatencyStage, int] = {}
        self._transferred = False

    def __repr__(self) -> str:
        return "VoiceLatencyTrace()"

    @property
    def generation(self) -> int:
        return self._generation

    @property
    def active(self) -> bool:
        return self._outcome is LatencyOutcome.ACTIVE

    def _read_clock(self) -> int | None:
        try:
            value = self._clock_ns()
        except Exception:
            return None
        return value if type(value) is int and value >= 0 else None

    def _owns(self, generation: int) -> bool:
        return self.active and type(generation) is int and generation == self._generation

    def mark(self, stage: LatencyStage | str, *, generation: int) -> bool:
        if not self._owns(generation):
            return False
        try:
            stage = LatencyStage(stage)
        except (ValueError, TypeError):
            return False
        if stage in self._marks:
            return False
        if self._marks and _ORDER[stage] < max(_ORDER[old] for old in self._marks):
            return False
        if stage in {LatencyStage.RECORDING_END, LatencyStage.STT_READY} and self._origin != "dictation":
            return False
        if self._origin == "response_only" and stage in {LatencyStage.SENT, LatencyStage.FIRST_CONTENT}:
            return False
        required = _REQUIRES.get(stage)
        if self._origin == "response_only" and stage is LatencyStage.FIRST_PCM:
            required = None
        if required is not None and required not in self._marks:
            return False
        if stage is LatencyStage.SENT and self._origin == "dictation" and LatencyStage.STT_READY not in self._marks:
            return False
        now = self._read_clock()
        if now is None or now < self._last:
            return False
        self._marks[stage] = now
        self._last = now
        return True

    def transfer_to_reply(self, generation: int) -> bool:
        """Carry a reviewed dictation into a new reply, once, before SENT.

        The controller must first verify the session and draft lineage. This
        object deliberately stores neither, so it cannot make that decision.
        """
        if (not self.active or self._origin != "dictation" or
                type(generation) is not int or generation <= self._generation or
                LatencyStage.STT_READY not in self._marks or
                LatencyStage.SENT in self._marks or self._transferred):
            return False
        self._generation = generation
        self._transferred = True
        return True

    def finish(self, outcome: LatencyOutcome | str, *, generation: int) -> bool:
        if not self._owns(generation):
            return False
        try:
            outcome = LatencyOutcome(outcome)
        except (ValueError, TypeError):
            return False
        if outcome is LatencyOutcome.ACTIVE:
            return False
        if outcome is LatencyOutcome.COMPLETED and LatencyStage.OUTPUT_PROGRESS not in self._marks:
            return False
        if outcome is LatencyOutcome.NO_AUDIO and LatencyStage.FIRST_PCM in self._marks:
            return False
        now = self._read_clock()
        if now is None or now < self._last:
            return False
        self._outcome = outcome
        self._closed_at = now
        self._last = now
        return True

    def as_record(self) -> dict:
        """A fresh JSON-compatible snapshot containing only closed fields.

        A missing observation stays None. No transcript, PCM, filename, model,
        session, credential, wall-clock date, or caller-provided label is held.
        """
        def elapsed(start: LatencyStage, end: LatencyStage) -> float | None:
            if start not in self._marks or end not in self._marks:
                return None
            return round((self._marks[end] - self._marks[start]) / 1_000_000, 3)

        stt = elapsed(LatencyStage.RECORDING_END, LatencyStage.STT_READY)
        reply = elapsed(LatencyStage.SENT, LatencyStage.OUTPUT_PROGRESS)
        system_wait = reply if self._origin == "typed" else (
            round(stt + reply, 3) if stt is not None and reply is not None else None)
        return {
            "schema": 1,
            "trace_id": self._trace_id,
            "generation": self._generation,
            "origin": self._origin,
            "outcome": self._outcome.value,
            "output_observation": "device_progress_not_acoustic",
            "recording_observation": "push_to_talk_release" if self._origin == "dictation" else None,
            "stages_ms": {stage.value: (round((self._marks[stage] - self._created) / 1_000_000, 3)
                                        if stage in self._marks else None) for stage in LatencyStage},
            "durations_ms": {
                "recording_to_stt": stt,
                "human_review": elapsed(LatencyStage.STT_READY, LatencyStage.SENT),
                "sent_to_content": elapsed(LatencyStage.SENT, LatencyStage.FIRST_CONTENT),
                "content_to_pcm": elapsed(LatencyStage.FIRST_CONTENT, LatencyStage.FIRST_PCM),
                "sent_to_pcm": elapsed(LatencyStage.SENT, LatencyStage.FIRST_PCM),
                "pcm_to_output": elapsed(LatencyStage.FIRST_PCM, LatencyStage.OUTPUT_PROGRESS),
                "sent_to_output": reply,
                "recording_to_output": elapsed(LatencyStage.RECORDING_END, LatencyStage.OUTPUT_PROGRESS),
                "system_wait_excluding_review": system_wait,
            },
            "closed_after_ms": (round((self._closed_at - self._created) / 1_000_000, 3)
                                if self._closed_at is not None else None),
        }
