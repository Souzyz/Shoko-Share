import pytest
from PySide6.QtMultimedia import QtAudio

from asuna.interfaces.desktop import voice_audio as audio


class Device:
    def isNull(self): return False
    def isFormatSupported(self, fmt): return True


class Sink:
    def __init__(self, *args):
        self.written = bytearray()
        self.reset_called = False
        self._time = 0
    def setBufferSize(self, n): pass
    def start(self): return self
    def error(self): return QtAudio.Error.NoError
    def state(self): return QtAudio.State.ActiveState if self.written else QtAudio.State.IdleState
    def write(self, block):
        self.written.extend(block)
        return len(block)
    def bytesFree(self): return 4096
    def processedUSecs(self): return self._time
    def reset(self): self.reset_called = True
    def deleteLater(self): pass


async def test_real_qt_enums_and_pcm_clock_not_packet_arrival(qtbot, monkeypatch):
    # QAudio.Error.NoError != QtAudio.Error.NoError in PySide6 6.11.1.
    # The fake deliberately uses the enums returned by the actual backend.
    monkeypatch.setattr(audio, "QAudioSink", Sink)
    monkeypatch.setattr(audio.QMediaDevices, "defaultAudioOutput", Device)
    player = audio.PcmPlayer()
    values = []
    player.level.connect(values.append)
    player.start()
    sink = player._sink
    await player.write(b"\0\x10" * 2400)
    assert sink.written and not values[-1]  # arrival is not yet lip motion
    player._meter()
    assert values[-1] == 0  # active backend but no processed sample yet
    sink._time = 50_000
    player._meter()
    assert values[-1] > 0
    sink._time = 100_000
    player._meter()
    assert values[-1] == 0
    player.stop()
    assert sink.reset_called and not player._clock.isActive() and not player._levels


def test_microphone_overflow_discards_instead_of_truncating(qtbot):
    mic = audio.Microphone(1)
    class Input:
        def read(self, n): return b"\0" * n
    mic._io = Input()
    signaled = []
    mic.limit_reached.connect(lambda: signaled.append(True))
    mic._read()
    assert signaled == [True] and not mic._data and mic._io is None


async def test_gesture_marker_follows_played_pcm_and_stop_clears_it(qtbot, monkeypatch):
    monkeypatch.setattr(audio, "QAudioSink", Sink)
    monkeypatch.setattr(audio.QMediaDevices, "defaultAudioOutput", Device)
    player = audio.PcmPlayer()
    gestures = []
    player.start()
    await player.write(b"\0\x10" * 2400)
    player.at_next_audio(lambda: gestures.append("next phrase"))
    await player.write(b"\0\x10" * 2400)
    player._sink._time = 50_000
    player._meter()
    assert gestures == []
    player._sink._time = 101_000
    player._meter()
    assert gestures == ["next phrase"]
    player.at_next_audio(lambda: gestures.append("cancelled"))
    player.stop()
    assert not player._markers
    player._meter()
    assert gestures == ["next phrase"]


def test_monitoring_emits_bounded_pcm_without_accumulating_recording(qtbot):
    mic = audio.Microphone(1)
    class Input:
        def read(self, n): return b"\0" * n
    mic._io, mic._monitoring = Input(), True
    lengths = []
    mic.pcm_ready.connect(lambda pcm: lengths.append(len(pcm)))
    for _ in range(10): mic._read()
    assert lengths == [32000] * 10 and mic._data == b""
    mic.discard()
    assert not mic._monitoring and mic._io is None
