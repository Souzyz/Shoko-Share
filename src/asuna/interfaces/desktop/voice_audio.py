"""Native Qt audio, constructed lazily after an explicit user action."""
import asyncio
from array import array
from collections import deque
import math
import sys

from PySide6.QtCore import QObject, QTimer, Signal
from PySide6.QtMultimedia import QtAudio, QAudioFormat, QAudioSink, QAudioSource, QMediaDevices

from asuna.voice.fish import VoiceError, SAMPLE_RATE, PCM_BYTES_PER_SECOND
from asuna.voice.stt import MIC_RATE


def pcm_format(rate: int) -> QAudioFormat:
    fmt = QAudioFormat()
    fmt.setSampleRate(rate)
    fmt.setChannelCount(1)
    fmt.setSampleFormat(QAudioFormat.SampleFormat.Int16)
    return fmt


def amplitude(pcm: bytes) -> float:
    samples = array("h")
    samples.frombytes(pcm)
    if sys.byteorder != "little":
        samples.byteswap()
    if not samples:
        return 0.0
    rms = math.sqrt(sum(float(x) * x for x in samples) / len(samples)) / 32768
    return min(1.0, max(0.0, (rms - 0.008) * 7))


class Microphone(QObject):
    limit_reached = Signal()
    failed = Signal()
    pcm_ready = Signal(bytes)

    def __init__(self, max_seconds: int, parent=None):
        super().__init__(parent)
        self._limit = max_seconds * MIC_RATE * 2
        self._data = bytearray()
        self._source = None
        self._io = None
        self._monitoring = False
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(max_seconds * 1000)
        self._timer.timeout.connect(self._expired)

    def start(self) -> None:
        self.discard()
        device = QMediaDevices.defaultAudioInput()
        fmt = pcm_format(MIC_RATE)
        if device.isNull() or not device.isFormatSupported(fmt):
            raise VoiceError("microphone")
        self._source = QAudioSource(device, fmt, self)
        self._source.setBufferSize(MIC_RATE // 5 * 2)
        self._io = self._source.start()
        if self._io is None or self._source.error() != QtAudio.Error.NoError:
            self.discard()
            raise VoiceError("microphone")
        self._io.readyRead.connect(self._read)
        self._source.stateChanged.connect(self._state)
        self._timer.start()

    def start_monitoring(self) -> None:
        self.start()
        self._monitoring = True
        # Playback owns the lifetime; input is streamed, never accumulated.
        self._timer.stop()

    def _state(self, state) -> None:
        if (self._source is not None and state == QtAudio.State.StoppedState
                and self._source.error() != QtAudio.Error.NoError):
            self.discard()
            self.failed.emit()

    def _read(self) -> None:
        if self._io is None:
            return
        if self._monitoring:
            part = bytes(self._io.read(MIC_RATE * 2))
            self.pcm_ready.emit(part)
            return
        # One extra byte detects overflow; never build an unbounded recording.
        part = bytes(self._io.read(self._limit - len(self._data) + 1))
        if len(self._data) + len(part) > self._limit:
            self._expired()
            return
        self._data.extend(part)

    def finish(self) -> bytes:
        self._read()
        pcm = bytes(self._data)
        self.discard()
        return pcm

    def discard(self) -> None:
        self._timer.stop()
        self._monitoring = False
        self._io = None
        source, self._source = self._source, None
        if source is not None:
            source.stop()
            source.deleteLater()
        self._data.clear()

    def _expired(self) -> None:
        self.discard()
        self.limit_reached.emit()


class PcmPlayer(QObject):
    level = Signal(float)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._sink = None
        self._io = None
        self._written = 0
        self._levels = deque()
        self._markers = deque()
        self._first_progress = None
        self._clock = QTimer(self)
        self._clock.setInterval(40)
        self._clock.timeout.connect(self._meter)

    def start(self) -> None:
        self.stop()
        device = QMediaDevices.defaultAudioOutput()
        fmt = pcm_format(SAMPLE_RATE)
        if device.isNull() or not device.isFormatSupported(fmt):
            raise VoiceError("speaker")
        self._sink = QAudioSink(device, fmt, self)
        self._sink.setBufferSize(PCM_BYTES_PER_SECOND // 4)  # 250 ms backpressure
        self._io = self._sink.start()
        if self._io is None or self._sink.error() != QtAudio.Error.NoError:
            self.stop()
            raise VoiceError("speaker")
        self._clock.start()

    async def write(self, pcm: bytes) -> None:
        if len(pcm) % 2:
            raise VoiceError("audio_format")
        offset = 0
        while offset < len(pcm):
            self._check()
            available = self._sink.bytesFree() // 2 * 2
            if available:
                chunk = pcm[offset:offset + available]
                count = self._io.write(chunk)
                if count < 0 or count % 2:
                    raise VoiceError("speaker")
                if count:
                    self._written += count
                    self._levels.append((self._written / PCM_BYTES_PER_SECOND,
                                         amplitude(chunk[:count])))
                    offset += count
            if offset < len(pcm):
                await asyncio.sleep(.01)

    async def drain(self) -> None:
        while self._sink is not None:
            self._check()
            if self._sink.state() == QtAudio.State.IdleState:
                # Short replies can drain between 40 ms timer ticks. Observe
                # the device clock once before clearing its pending markers.
                self._meter()
                return
            await asyncio.sleep(.01)

    def _check(self) -> None:
        if self._sink is None or self._sink.error() not in {QtAudio.Error.NoError, QtAudio.Error.UnderrunError}:
            raise VoiceError("speaker")

    def _meter(self) -> None:
        if self._sink is None:
            return
        # Device-processed clock, not received bytes or text-length estimates.
        played = self._sink.processedUSecs() / 1_000_000
        if played > 0 and self._written > 0 and self._first_progress is not None:
            callback, self._first_progress = self._first_progress, None
            callback()
        while self._markers and played > self._markers[0][0]:
            _, callback = self._markers.popleft()
            callback()
        while self._levels and self._levels[0][0] <= played:
            self._levels.popleft()
        active = self._sink.state() == QtAudio.State.ActiveState
        self.level.emit(self._levels[0][1] if played > 0 and active and self._levels else 0.0)

    def at_next_audio(self, callback) -> None:
        self._markers.append((self._written / PCM_BYTES_PER_SECOND, callback))

    def at_first_progress(self, callback) -> None:
        """Observe processed samples once, separately from avatar markers."""
        self._first_progress = callback

    def stop(self) -> None:
        self._clock.stop()
        self._io = None
        sink, self._sink = self._sink, None
        if sink is not None:
            sink.reset()  # discard, not stop() which may drain on Linux
            sink.deleteLater()
        self._levels.clear()
        self._markers.clear()
        self._first_progress = None
        self._written = 0
        self.level.emit(0.0)
