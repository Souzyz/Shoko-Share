"""Contrato de acoplamiento: los píxeles reales se comprueban aparte en Windows."""
from pathlib import Path
from types import SimpleNamespace
import ctypes
import pytest
from asuna.interfaces.desktop.avatar_host import AvatarHost
from asuna.interfaces.desktop.avatar import AvatarCompanion
from test_desktop_avatar import state
from asuna.interfaces.presentation.dtos import dto_de_presencia


def test_sin_soporte_no_busca_ventanas(qapp, monkeypatch):
    host = AvatarHost()
    monkeypatch.setattr(host, 'supported', lambda: False)
    assert host.launch_arguments() == [] and not host.attach(123)
    assert host._api is None


def test_argumentos_usan_solo_el_host_propio(qapp, monkeypatch):
    host = AvatarHost()
    monkeypatch.setattr(host, 'supported', lambda: True)
    assert host.launch_arguments() == ['-parentHWND', str(int(host.winId())), 'delayed']
    events = []; host.embedded_changed.connect(events.append)
    host.reset()
    assert events == [False] and host.isHidden()


def test_tick_intenta_acoplar_solo_su_pid(qapp, monkeypatch):
    pids = []
    host = SimpleNamespace(attach=lambda pid: pids.append(pid) or True)
    c = AvatarCompanion(Path('unused.exe'), lambda: dto_de_presencia(state()), host=host)
    monkeypatch.setattr(type(c), 'running', property(lambda _: True))
    monkeypatch.setattr(c.process, 'processId', lambda: 77)
    c._endpoint = 'test'
    monkeypatch.setattr(c, '_send', lambda _: None)
    c._tick()
    assert pids == [77]
    c._stopping = True; c._tick()
    assert pids == [77]


@pytest.mark.skipif(not hasattr(ctypes, 'WINFUNCTYPE'), reason='ABI Win32')
def test_ventana_de_otro_pid_no_se_toca(qapp, monkeypatch):
    class Fn:
        def __init__(self, call): self.call = call
        def __call__(self, *args): return self.call(*args)
    api = SimpleNamespace(EnumWindows=Fn(lambda cb, _: cb(99, 0)),
                          EnumChildWindows=Fn(lambda parent, cb, _: cb(100, 0)))
    host = AvatarHost()
    monkeypatch.setattr(host, 'supported', lambda: True)
    monkeypatch.setattr(host, '_user32', lambda: api)
    monkeypatch.setattr(host, '_owned', lambda hwnd, pid: False)
    # Sin siquiera GetClassName/SetParent en el doble: tocar uno fallaría.
    assert not host.attach(77)
    assert host._hwnd == 0
