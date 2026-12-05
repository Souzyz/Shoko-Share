import pytest
from pathlib import Path
from types import SimpleNamespace

from test_desktop_avatar import ipc, packet_from
from test_avatar_interaction import acknowledge
from asuna.interfaces.desktop.voice_audio import amplitude
from asuna.interfaces.desktop.avatar import AvatarCompanion


def test_level_uses_pcm_not_text():
    assert amplitude(b"\0\0" * 100) == 0
    assert 0 < amplitude(b"\0\x10" * 100) <= 1
    assert amplitude(b"\xff\x7f" * 100) == 1


def test_legacy_avatar_receives_no_new_fields(qtbot, ipc):
    c, server, _, peers = ipc
    c._protocol = 4
    c.set_speech_level(.5)
    assert c._speech_level == 0 and not c._busy


def test_new_avatar_process_starts_with_no_stale_speech():
    class Process:
        def setProgram(self, value): pass
        def setWorkingDirectory(self, value): pass
        def setArguments(self, value): pass
        def start(self): pass
    c = SimpleNamespace(running=False, _closed=False, _speech_level=.7,
                        cancel_automatic=lambda: None, executable=Path("unused"),
                        process=Process(), host=None)
    AvatarCompanion.start(c)
    try:
        assert c._speech_level == 0
    finally:
        c._temp.cleanup()


def test_v5_stop_supersedes_in_flight_mouth_open(qtbot, ipc):
    c, server, _, peers = ipc
    c._protocol = 5
    c.set_speech_level(.6)
    peer, packet = packet_from(qtbot, server, peers)
    assert packet["speech_level"] == .6
    assert packet["version"] == 5 and "text" not in packet
    c.set_speech_level(0)
    assert c._speech_level == 0
    acknowledge(peer, packet, changes={"activity": "idle"})
    peer, stopped = packet_from(qtbot, server, peers)
    assert stopped["speech_level"] == 0
    # Mouth silence must not advance the context which cancels body gestures.
    assert stopped["context"] == packet["context"]
    acknowledge(peer, stopped, changes={"activity": "idle"})
    qtbot.waitUntil(lambda: not c._busy)


def test_v5_busy_audio_coalesces_latest_level_without_body_invalidation(qtbot, ipc):
    c, server, _, peers = ipc
    c._protocol = 5
    c.set_speech_level(.2)
    peer, first = packet_from(qtbot, server, peers)
    for level in (.3, .5, .7):
        c.set_speech_level(level)
    assert c._sequence == first["sequence"]
    acknowledge(peer, first, changes={"activity": "idle"})
    peer, latest = packet_from(qtbot, server, peers)
    assert latest["speech_level"] == .7
    assert latest["context"] == first["context"]
    acknowledge(peer, latest, changes={"activity": "idle"})
    qtbot.waitUntil(lambda: not c._busy)


@pytest.mark.parametrize("value", [True,-.1,1.1,float("nan"),float("inf"),"hello"])
def test_level_is_closed_numeric_not_a_command(ipc, value):
    with pytest.raises(ValueError):
        ipc[0].set_speech_level(value)
