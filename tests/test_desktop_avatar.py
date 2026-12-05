"""Avatar: nueva funcionalidad opt-in, protocolo sin texto, IPC Qt real.

Los procesos de estas pruebas son Python desechables; Unity se comprueba en QA
nativo aparte. Los imports ausentes en el padre no se cuentan como regresiones.
"""
import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
import sys
import uuid

import pytest
from PySide6.QtCore import QProcess
from PySide6.QtNetwork import QLocalServer

from asuna.core.conversation import PresenciaCompartida
from asuna.core.presence.models import PresenceMode, PresenceOrigin, PresenceState
from asuna.interfaces.presentation.dtos import dto_de_presencia
from asuna.interfaces.presentation.facade import PresentationFacade
from asuna.interfaces.desktop import motion
from asuna.interfaces.desktop.avatar import AvatarCompanion, configured_avatar, read_endpoint, visual_packet, attach_avatar

NOW = datetime(2026, 9, 13, tzinfo=timezone.utc)


def state(mode=PresenceMode.CALMA, intensity=0):
    return PresenceState(modo=mode, intensidad=intensity, desde=NOW,
                         ultimo_impulso=NOW, ultima_actividad=NOW,
                         origen=PresenceOrigin.INICIAL)


@pytest.mark.parametrize("mode,intensity", [(m, i) for m in PresenceMode
    for i in ([0] if m == PresenceMode.CALMA else [1, 2, 3])])
def test_only_canonical_visual_fields(mode, intensity):
    result = visual_packet(dto_de_presencia(state(mode, intensity)), True)
    assert set(result) == {"command", "modo", "intensidad", "expresion_facial", "reduced_motion"}
    assert result["modo"] == mode.value and result["intensidad"] == intensity
    assert result["reduced_motion"] is True


def test_revalidate_even_unchecked_construct():
    p = dto_de_presencia(state()).model_copy(update={"intensidad": 3})
    with pytest.raises(ValueError):
        visual_packet(p, False)
    with pytest.raises(ValueError):
        visual_packet({"modo": "calma"}, False)
    with pytest.raises(ValueError):
        visual_packet(dto_de_presencia(state()), 1)


def test_projection_never_commits_or_restarts_decay():
    original = state(PresenceMode.TERNURA, 3)
    shared = PresenciaCompartida(enabled=True, inicial=original)
    fake = SimpleNamespace(_conversation=SimpleNamespace(leer_presencia=shared.leer),
                           _clock=lambda: NOW + timedelta(seconds=600))
    for _ in range(30):
        result = PresentationFacade.get_presence(fake)
        assert result.modo == PresenceMode.TERNURA and result.intensidad == 2
    assert shared.referencia is original
    fake._clock = lambda: NOW + timedelta(seconds=7200)
    assert PresentationFacade.get_presence(fake).modo == PresenceMode.CALMA
    assert shared.referencia is original


def test_opt_in_absolute_existing_exe_only(tmp_path, monkeypatch):
    assert configured_avatar() is None
    path = tmp_path / "Avatar with spaces.exe"
    path.touch()
    monkeypatch.setenv("ASUNA_AVATAR_EXE", str(path))
    assert configured_avatar() == path
    for wrong in ("avatar.exe", str(tmp_path), str(tmp_path / "missing.exe")):
        monkeypatch.setenv("ASUNA_AVATAR_EXE", wrong)
        assert configured_avatar() is None


@pytest.mark.parametrize("patch", [{"version": 1}, {"pipe": "other"}, {"pipe": "ShokoStudio-0123456789ABCDEF-99"},
    {"session": "../../x"}, {"session": 3}, {"pipe": "\\\\server\\pipe\\something"}])
def test_endpoint_tied_to_owned_pid(tmp_path, patch):
    raw = {"version": 2, "pipe": "ShokoStudio-0123456789ABCDEF-42", "session": "a" * 32}
    target = tmp_path / "bridge.json"
    target.write_text(json.dumps(raw))
    assert read_endpoint(target, 42) == (raw["pipe"], raw["session"])
    target.write_text(json.dumps(raw | patch))
    with pytest.raises(ValueError):
        read_endpoint(target, 42)


def test_oversize_endpoint(tmp_path):
    p = tmp_path / "bridge.json"
    p.write_bytes(b" " * 1025)
    with pytest.raises(ValueError):
        read_endpoint(p, 42)


@pytest.fixture
def ipc(qtbot):
    server = QLocalServer()
    assert server.listen("asuna-avatar-test-" + uuid.uuid4().hex)
    value = [dto_de_presencia(state())]
    client = AvatarCompanion(Path(sys.executable), lambda: value[0])
    client.process.start(sys.executable, ["-c", "import time; time.sleep(30)"])
    qtbot.waitUntil(lambda: client.process.state() == QProcess.ProcessState.Running)
    client._endpoint = server.serverName()
    client._session = "b" * 32
    saved = motion.reduced_motion()
    peers = []
    yield client, server, value, peers
    client._closed = True
    client.timer.stop()
    client._reset_socket()
    client.process.kill()
    qtbot.waitUntil(lambda: not client.running, timeout=2000)
    for peer in peers:
        peer.abort()
    server.close()
    client.deleteLater()
    motion.set_reduced_motion(saved)


def packet_from(qtbot, server, peers):
    qtbot.waitUntil(server.hasPendingConnections)
    peer = server.nextPendingConnection()
    peers.append(peer)
    qtbot.waitUntil(peer.canReadLine)
    return peer, json.loads(bytes(peer.readLine()))


def test_real_ipc_ack_reduction_no_stale_queue(qtbot, ipc):
    c, server, values, peers = ipc
    acks = []
    c.synced.connect(lambda: acks.append(True))
    motion.set_reduced_motion(False)
    c._tick()
    peer, packet = packet_from(qtbot, server, peers)
    assert packet["modo"] == "calma" and packet["sequence"] == 1
    values[0] = dto_de_presencia(state(PresenceMode.JUEGO, 2))
    for _ in range(20):
        c._tick()
    assert c._sequence == 1  # no crece cola durante una conexión
    peer.write(b'{"accepted":true}\n'); peer.flush()
    qtbot.waitUntil(lambda: len(acks) == 1)
    motion.set_reduced_motion(True)  # mismo consumidor real de la acción Qt
    peer, packet = packet_from(qtbot, server, peers)
    assert packet["modo"] == "juego" and packet["reduced_motion"] is True
    assert packet["sequence"] == 2
    peer.write(b'{"accepted":true}\n'); peer.flush()
    qtbot.waitUntil(lambda: len(acks) == 2)


def test_missing_ack_timeout_does_not_block_or_claim_success(qtbot, ipc):
    c, server, values, peers = ipc
    acks = []
    c.synced.connect(lambda: acks.append(True))
    c._tick()
    packet_from(qtbot, server, peers)
    qtbot.waitUntil(lambda: not c._busy, timeout=3500)
    assert acks == [] and c.running


@pytest.mark.parametrize("response", [b'{"accepted":false}\n', b'{"accepted":1}\n', b'broken\n', b'x'*129])
def test_bad_ack_is_not_success(qtbot, ipc, response):
    c, server, values, peers = ipc
    acks = []
    c.synced.connect(lambda: acks.append(True))
    c._tick()
    peer, _ = packet_from(qtbot, server, peers)
    peer.write(response); peer.flush()
    qtbot.waitUntil(lambda: not c._busy)
    assert acks == []


def test_stop_targets_only_owned_child(qtbot, ipc):
    c, server, values, peers = ipc
    unrelated = QProcess()
    unrelated.start(sys.executable, ["-c", "import time; time.sleep(30)"])
    qtbot.waitUntil(lambda: unrelated.state() == QProcess.ProcessState.Running)
    try:
        c.stop()
        peer, packet = packet_from(qtbot, server, peers)
        assert packet["command"] == "shutdown"
        qtbot.waitUntil(lambda: not c.running, timeout=4000)
        assert unrelated.state() == QProcess.ProcessState.Running
        assert not c.timer.isActive()
    finally:
        unrelated.kill()
        qtbot.waitUntil(lambda: unrelated.state() == QProcess.ProcessState.NotRunning)


def test_no_configuration_no_process_or_reader(qtbot):
    from asuna.interfaces.desktop.main_window import MainWindow
    window = MainWindow(); qtbot.addWidget(window)
    assert attach_avatar(window, object()) is None
    assert not window.avatar_action.isEnabled()


async def test_real_service_only_committed_presence(tmp_path):
    from test_presence_transaccional import build, Proveedor, Compuerta, PERSONA_FILES, NOW as T
    from test_presentation_facade import make
    from asuna.storage.db import Database
    from asuna.storage.migrations_runner import apply_migrations
    root = tmp_path / "persona"
    root.mkdir()
    for name, content in PERSONA_FILES.items():
        (root / name).write_text(content, encoding="utf-8")
    db = Database(tmp_path / "core.db")
    await apply_migrations(db)
    provider = Proveedor()
    gate = Compuerta()
    provider.compuertas[1] = gate
    core = build(db, root, provider)
    store, facade, *_rest, clock = await make(tmp_path, conversation=core)
    clock.m = T
    try:
        pending = asyncio.create_task(facade.send_message("avatar-test", "lo logré"))
        await asyncio.wait_for(gate.alcanzada.wait(), 2)
        before = core.presencia.referencia
        assert facade.get_presence().modo == PresenceMode.CALMA
        assert core.presencia.referencia is before
        gate.abrir.set()
        reply = await pending
        assert reply.persistida
        assert facade.get_presence().modo == PresenceMode.ENTUSIASMO
        assert visual_packet(facade.get_presence(), False)["intensidad"] == 1
        generation = core.presencia.generacion
        for _ in range(10):
            facade.get_presence()
        assert core.presencia.generacion == generation
        gate2 = Compuerta(); provider.compuertas[2] = gate2
        clock.m = T + timedelta(seconds=61)
        pending = asyncio.create_task(facade.send_message("avatar-test", "estoy agotado"))
        await asyncio.wait_for(gate2.alcanzada.wait(), 2)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert facade.get_presence().modo == PresenceMode.ENTUSIASMO
        assert core.presencia.generacion == generation
    finally:
        await store.close(); await db.close()


def test_failed_start_releases_own_runtime(qtbot, tmp_path, monkeypatch):
    import asuna.interfaces.desktop.avatar as module
    created = []
    original = module.tempfile.TemporaryDirectory
    def tracked(**kwargs):
        item = original(**kwargs); created.append(Path(item.name)); return item
    monkeypatch.setattr(module.tempfile, "TemporaryDirectory", tracked)
    c = AvatarCompanion(tmp_path / "missing.exe", lambda: dto_de_presencia(state()))
    events = []; c.running_changed.connect(events.append)
    c.start()
    qtbot.waitUntil(lambda: c._temp is None)
    assert created and not created[0].exists() and events[-1] is False
    assert not c.timer.isActive()
    c.deleteLater()


def test_optional_avatar_handles_temp_failure(qtbot, monkeypatch):
    import asuna.interfaces.desktop.avatar as module
    def fail(**kwargs):
        raise OSError("synthetic failure")
    monkeypatch.setattr(module.tempfile, "TemporaryDirectory", fail)
    c = AvatarCompanion(Path(sys.executable), lambda: dto_de_presencia(state()))
    events = []; c.running_changed.connect(events.append)
    c.start()
    assert not c.running and events == [False]
    assert not c.timer.isActive()
    c.deleteLater()
