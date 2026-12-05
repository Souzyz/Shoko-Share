"""Manos · navegador de Shoko por CDP, sin navegador real.

- WebSocket RFC 6455 contra un servidor asyncio escrito aquí (127.0.0.1):
  apretón de manos, tramas enmascaradas, fragmentación, ping/pong, cierre,
  límite de tamaño y errores de protocolo.
- Solo loopback literal (sin DNS ni conexión para lo demás).
- `CdpConnection` sobre ese servidor: emparejamiento por id, errores,
  eventos, plazos, cancelación y cierre.
- Lógica pura del navegador: guardián de envíos, orígenes, URLs, nombres de
  descarga y colisiones, campos sensibles, perfil y ejecutable.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import os
import re
import struct
from pathlib import Path

import pytest

from asuna.hands.cdp import browser as browser_mod
from asuna.hands.cdp import websocket as ws_mod
from asuna.hands.cdp.browser import (
    ShokoBrowser,
    build_launch_args,
    candidate_executables,
    classify_sensitive_field,
    clickable_point,
    collision_name,
    discover_executable,
    normalize_key,
    normalize_origin,
    normalize_submit_policy,
    parse_devtools_active_port,
    png_dimensions,
    prepare_profile_dir,
    reserve_destination,
    sanitize_download_name,
    submission_allowed,
    validate_executable,
    validate_navigation_url,
)
from asuna.hands.cdp.browser import download_url_matches, guard_problem, parse_oversized_request, split_text_chunks
from asuna.hands.cdp.client import OVERSIZED_EVENT, CdpConnection, classify_cdp_error
from asuna.hands.cdp.websocket import (
    OversizedMessage,
    WebSocketClosed,
    expected_accept,
    mask_payload,
    parse_loopback_url,
)
from asuna.hands.models import ERROR_CODES, HandsError
from asuna.hands.ports import PageInfo

# --- servidor WebSocket de prueba ------------------------------------------------


class Peer:
    """Lado servidor de una conexión: lee tramas del cliente y escribe las suyas."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.reader = reader
        self.writer = writer
        self.done = asyncio.Event()

    async def read_frame(self) -> tuple[bool, int, bool, bytes]:
        b1, b2 = await self.reader.readexactly(2)
        fin, opcode, masked, n = bool(b1 & 0x80), b1 & 0x0F, bool(b2 & 0x80), b2 & 0x7F
        if n == 126:
            (n,) = struct.unpack("!H", await self.reader.readexactly(2))
        elif n == 127:
            (n,) = struct.unpack("!Q", await self.reader.readexactly(8))
        key = await self.reader.readexactly(4) if masked else b""
        payload = await self.reader.readexactly(n)
        if masked:
            payload = mask_payload(payload, key)
        return fin, opcode, masked, payload

    async def read_json(self) -> dict:
        _fin, opcode, masked, payload = await self.read_frame()
        assert opcode == 0x1 and masked
        return json.loads(payload.decode("utf-8"))

    async def send_frame(self, opcode: int, payload: bytes = b"", *, fin: bool = True, mask: bool = False,
                         rsv: int = 0) -> None:
        first = (0x80 if fin else 0) | rsv | opcode
        n = len(payload)
        if n < 126:
            header = struct.pack("!BB", first, (0x80 if mask else 0) | n)
        elif n < 65536:
            header = struct.pack("!BBH", first, (0x80 if mask else 0) | 126, n)
        else:
            header = struct.pack("!BBQ", first, (0x80 if mask else 0) | 127, n)
        if mask:
            key = b"\x01\x02\x03\x04"
            header += key
            payload = mask_payload(payload, key)
        self.writer.write(header + payload)
        await self.writer.drain()

    async def send_json(self, message: dict) -> None:
        await self.send_frame(0x1, json.dumps(message).encode("utf-8"))


def _ok_response(key: str, extra: str = "") -> str:
    return ("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {expected_accept(key)}\r\n{extra}\r\n")


class FakeWsServer:
    """Servidor WebSocket mínimo en 127.0.0.1 (solo para pruebas)."""

    def __init__(self, handler=None, *, respond=_ok_response) -> None:
        self.handler = handler
        self.respond = respond
        self.requests: list[str] = []
        self.errors: list[BaseException] = []
        self.peers: asyncio.Queue[Peer] = asyncio.Queue()
        self._tasks: set[asyncio.Task] = set()

    async def __aenter__(self) -> "FakeWsServer":
        self.server = await asyncio.start_server(self._client, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc: object) -> None:
        self.server.close()
        for task in list(self._tasks):
            task.cancel()
        with contextlib.suppress(Exception, asyncio.CancelledError):
            await asyncio.wait_for(self.server.wait_closed(), 2)

    @property
    def url(self) -> str:
        return f"ws://127.0.0.1:{self.port}/devtools/browser/prueba"

    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._tasks.add(asyncio.current_task())
        try:
            head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1")
            self.requests.append(head)
            key = re.search(r"(?im)^sec-websocket-key:\s*(\S+)", head).group(1)
            response = self.respond(key)
            if response is None:
                await asyncio.sleep(3600)  # nunca responde
                return
            writer.write(response.encode("latin-1"))
            await writer.drain()
            peer = Peer(reader, writer)
            if self.handler is not None:
                await self.handler(peer)
            else:
                await self.peers.put(peer)
                await peer.done.wait()
        except (asyncio.CancelledError, asyncio.IncompleteReadError, ConnectionError):
            pass
        except BaseException as exc:  # noqa: BLE001 - se reporta en la prueba
            self.errors.append(exc)
        finally:
            writer.close()
            self._tasks.discard(asyncio.current_task())


# --- WebSocket ---------------------------------------------------------------------


def test_accept_del_rfc_y_mascara():
    assert expected_accept("dGhlIHNhbXBsZSBub25jZQ==") == "s3pPLMBiTxaQ9kYGzzhZRbK+xOo="
    data = os.urandom(1000)
    key = b"\x9a\x01\xff\x10"
    assert mask_payload(mask_payload(data, key), key) == data
    assert mask_payload(b"abcd", b"\x00\x00\x00\x00") == b"abcd"
    assert mask_payload(b"", key) == b""


async def test_handshake_eco_y_tramas_enmascaradas():
    seen: list[tuple[int, bool, int]] = []

    async def echo(peer: Peer) -> None:
        while True:
            fin, opcode, masked, payload = await peer.read_frame()
            seen.append((opcode, masked, len(payload)))
            if opcode == 0x8:
                await peer.send_frame(0x8, payload)
                return
            await peer.send_frame(opcode, payload)

    async with FakeWsServer(echo) as server:
        ws = await ws_mod.connect(server.url, timeout_s=5)
        for text in ("hola ñandú", "x" * 300, "y" * 70_000):  # 7, 16 y 64 bits de longitud
            await ws.send_text(text)
            assert await ws.recv() == text
        await ws.send_binary(b"\x00\x01\x02")
        assert await ws.recv() == b"\x00\x01\x02"
        await ws.close()
        assert ws.closed and ws.close_code == 1000
    assert all(masked for _op, masked, _n in seen)
    assert [n for op, _m, n in seen if op == 0x1] == [len("hola ñandú".encode()), 300, 70_000]
    request = server.requests[0].lower()
    assert "sec-websocket-version: 13" in request and "upgrade: websocket" in request
    assert "origin:" not in request and "sec-websocket-extensions" not in request
    assert request.startswith("get /devtools/browser/prueba http/1.1")


async def test_fragmentacion_con_ping_intercalado():
    pong: asyncio.Future[bytes] = asyncio.get_running_loop().create_future()

    async def fragments(peer: Peer) -> None:
        await peer.send_frame(0x1, "hola ".encode(), fin=False)
        await peer.send_frame(0x9, b"p1")
        await peer.send_frame(0x0, "mun".encode(), fin=False)
        await peer.send_frame(0x0, "do ñ".encode(), fin=True)
        await peer.send_frame(0x2, b"\xff\x00", fin=False)
        await peer.send_frame(0x0, b"\x01", fin=True)
        _fin, opcode, masked, payload = await peer.read_frame()
        pong.set_result(payload if opcode == 0xA and masked else b"mal")
        await peer.done.wait()

    async with FakeWsServer(fragments) as server:
        ws = await ws_mod.connect(server.url, timeout_s=5)
        assert await ws.recv() == "hola mundo ñ"
        assert await ws.recv() == b"\xff\x00\x01"
        assert await asyncio.wait_for(pong, 2) == b"p1"
        ws.abort()


async def test_cierre_iniciado_por_el_servidor():
    echoed: asyncio.Future[tuple[int, bytes]] = asyncio.get_running_loop().create_future()

    async def closer(peer: Peer) -> None:
        await peer.send_frame(0x8, struct.pack("!H", 1001) + "adiós".encode())
        _fin, opcode, _masked, payload = await peer.read_frame()
        echoed.set_result((opcode, payload))

    async with FakeWsServer(closer) as server:
        ws = await ws_mod.connect(server.url, timeout_s=5)
        with pytest.raises(WebSocketClosed) as info:
            await ws.recv()
        assert info.value.close_code == 1001 and info.value.code == "browser_unavailable"
        assert "adiós" not in str(info.value) and "adiós" not in repr(info.value.detail)
        opcode, payload = await asyncio.wait_for(echoed, 2)
        assert opcode == 0x8 and struct.unpack("!H", payload[:2])[0] == 1001
        assert ws.closed
        with pytest.raises(WebSocketClosed):
            await ws.send_text("tarde")


@pytest.mark.parametrize("frames", [
    [(0x1, 200, True)],
    [(0x1, 60, False), (0x0, 60, True)],
])
async def test_limite_de_tamano_corta_con_1009(frames):
    got: asyncio.Future[int] = asyncio.get_running_loop().create_future()

    async def big(peer: Peer) -> None:
        for opcode, size, fin in frames:
            await peer.send_frame(opcode, b"a" * size, fin=fin)
        _fin, opcode, _masked, payload = await peer.read_frame()
        got.set_result(struct.unpack("!H", payload[:2])[0] if opcode == 0x8 else -1)

    async with FakeWsServer(big) as server:
        ws = await ws_mod.connect(server.url, timeout_s=5, max_message_bytes=100)
        with pytest.raises(WebSocketClosed) as info:
            await ws.recv()
        assert info.value.reason == "message_too_big" and info.value.close_code == 1009
        assert await asyncio.wait_for(got, 2) == 1009


@pytest.mark.parametrize("send, reason, code", [
    (lambda p: p.send_frame(0x1, b"hola", mask=True), "protocol_error", 1002),
    (lambda p: p.send_frame(0x1, b"hola", rsv=0x40), "protocol_error", 1002),
    (lambda p: p.send_frame(0x3, b"x"), "protocol_error", 1002),
    (lambda p: p.send_frame(0x0, b"sin inicio"), "protocol_error", 1002),
    (lambda p: p.send_frame(0x9, b"p" * 126), "protocol_error", 1002),
    (lambda p: p.send_frame(0x9, b"p", fin=False), "protocol_error", 1002),
    (lambda p: p.send_frame(0x1, b"\xff\xfe"), "invalid_utf8", 1007),
])
async def test_errores_de_protocolo_del_servidor(send, reason, code):
    async def bad(peer: Peer) -> None:
        await send(peer)
        with contextlib.suppress(Exception):
            await peer.read_frame()

    async with FakeWsServer(bad) as server:
        ws = await ws_mod.connect(server.url, timeout_s=5)
        with pytest.raises(WebSocketClosed) as info:
            await ws.recv()
        assert info.value.reason == reason and info.value.close_code == code
        assert ws.closed


async def test_dos_frames_de_datos_sin_continuacion_es_error():
    async def bad(peer: Peer) -> None:
        await peer.send_frame(0x1, b"a", fin=False)
        await peer.send_frame(0x1, b"b", fin=True)
        with contextlib.suppress(Exception):
            await peer.read_frame()

    async with FakeWsServer(bad) as server:
        ws = await ws_mod.connect(server.url, timeout_s=5)
        with pytest.raises(WebSocketClosed) as info:
            await ws.recv()
        assert info.value.reason == "protocol_error"


@pytest.mark.parametrize("respond, reason", [
    (lambda key: _ok_response("otra-clave"), "handshake_accept"),
    (lambda key: _ok_response(key, "Sec-WebSocket-Extensions: permessage-deflate\r\n"), "handshake_extensions"),
    (lambda key: _ok_response(key, "Sec-WebSocket-Protocol: chat\r\n"), "handshake_protocol"),
    (lambda key: "HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n", "handshake_status"),
    (lambda key: _ok_response(key).replace("Upgrade: websocket", "Upgrade: h2c"), "handshake_upgrade"),
])
async def test_apreton_de_manos_invalido(respond, reason):
    async with FakeWsServer(respond=respond) as server:
        with pytest.raises(HandsError) as info:
            await ws_mod.connect(server.url, timeout_s=5)
    assert info.value.code == "browser_unavailable" and info.value.detail["reason"] == reason


async def test_plazo_de_conexion():
    async with FakeWsServer(respond=lambda key: None) as server:
        loop = asyncio.get_running_loop()
        start = loop.time()
        with pytest.raises(HandsError) as info:
            await ws_mod.connect(server.url, timeout_s=0.3)
        assert info.value.code == "timeout"
        assert loop.time() - start < 2


async def test_puerto_cerrado_es_browser_unavailable():
    async with FakeWsServer() as server:
        port = server.port
    with pytest.raises(HandsError) as info:
        await ws_mod.connect(f"ws://127.0.0.1:{port}/x", timeout_s=1)
    assert info.value.code in ("browser_unavailable", "timeout")


async def test_cierre_limpio_acotado_si_el_servidor_no_responde():
    async def mute(peer: Peer) -> None:
        await peer.done.wait()

    async with FakeWsServer(mute) as server:
        ws = await ws_mod.connect(server.url, timeout_s=5)
        loop = asyncio.get_running_loop()
        start = loop.time()
        await ws.close(timeout_s=0.3)
        assert ws.closed and loop.time() - start < 2


@pytest.mark.parametrize("url, code", [
    ("ws://example.com/x", "policy_denied"),
    ("ws://127.0.0.1.nip.io:9222/x", "policy_denied"),
    ("ws://127.1:9222/x", "policy_denied"),
    ("ws://0.0.0.0:9222/x", "policy_denied"),
    ("ws://[::ffff:127.0.0.1]:9222/x", "policy_denied"),
    ("ws://192.168.1.10:9222/x", "policy_denied"),
    ("wss://127.0.0.1:9222/x", "policy_denied"),
    ("http://127.0.0.1:9222/x", "policy_denied"),
    ("ws://user:pw@127.0.0.1:9222/x", "policy_denied"),
    ("ws://127.0.0.1:9222/x#f", "invalid_args"),
    ("ws://127.0.0.1:99999/x", "invalid_args"),
    ("ws://127.0.0.1:92 22/x", "invalid_args"),
    ("", "invalid_args"),
])
async def test_solo_loopback_literal_sin_conectar(monkeypatch, url, code):
    async def forbidden(*args, **kwargs):
        raise AssertionError("no debe abrir ninguna conexión")

    monkeypatch.setattr(asyncio, "open_connection", forbidden)
    with pytest.raises(HandsError) as info:
        await ws_mod.connect(url, timeout_s=1)
    assert info.value.code == code


def test_parse_loopback_url_sin_dns():
    assert parse_loopback_url("ws://localhost:9222/a?b=1") == ("127.0.0.1", "localhost:9222", 9222, "/a?b=1")
    assert parse_loopback_url("ws://[::1]:9222/x") == ("::1", "[::1]:9222", 9222, "/x")
    assert parse_loopback_url("ws://LOCALHOST/") == ("127.0.0.1", "localhost", 80, "/")
    assert parse_loopback_url("ws://127.0.0.1:1") == ("127.0.0.1", "127.0.0.1:1", 1, "/")


async def test_localhost_se_conecta_a_127_sin_resolver():
    async def echo(peer: Peer) -> None:
        _fin, _op, _m, payload = await peer.read_frame()
        await peer.send_frame(0x1, payload)
        await peer.done.wait()

    async with FakeWsServer(echo) as server:
        ws = await ws_mod.connect(f"ws://localhost:{server.port}/x", timeout_s=5)
        await ws.send_text("eco")
        assert await ws.recv() == "eco"
        assert f"host: localhost:{server.port}" in server.requests[0].lower()
        ws.abort()


# --- CdpConnection ---------------------------------------------------------------


async def _cdp(server: FakeWsServer) -> tuple[CdpConnection, Peer]:
    conn = await CdpConnection.connect(server.url, timeout_s=5)
    peer = await asyncio.wait_for(server.peers.get(), 2)
    return conn, peer


async def test_cdp_empareja_por_id_y_sesion():
    async with FakeWsServer() as server:
        conn, peer = await _cdp(server)
        first = asyncio.create_task(conn.call("Uno.a", {"x": 1}, timeout_s=5))
        second = asyncio.create_task(conn.call("Dos.b", session_id="S1", timeout_s=5))
        m1, m2 = await peer.read_json(), await peer.read_json()
        assert m1["method"] == "Uno.a" and m1["params"] == {"x": 1} and "sessionId" not in m1
        assert m2["method"] == "Dos.b" and m2["sessionId"] == "S1" and m2["params"] == {}
        assert m1["id"] != m2["id"]
        await peer.send_json({"id": m2["id"], "result": {"r": 2}})
        await peer.send_json({"id": 9999, "result": {"ajeno": True}})  # id desconocido: se ignora
        await peer.send_json({"id": m1["id"], "result": {"r": 1}})
        assert await first == {"r": 1} and await second == {"r": 2}
        assert conn._pending == {}
        await conn.close(timeout_s=0.2)


async def test_cdp_errores_sin_contenido():
    secret = "texto de la página que no debe salir"
    async with FakeWsServer() as server:
        conn, peer = await _cdp(server)
        task = asyncio.create_task(conn.call("DOM.resolveNode", timeout_s=5))
        msg = await peer.read_json()
        await peer.send_json({"id": msg["id"], "error": {"code": -32000,
                                                         "message": "No node with given id found",
                                                         "data": secret}})
        with pytest.raises(HandsError) as info:
            await task
        assert info.value.code == "target_gone"
        assert info.value.detail == {"method": "DOM.resolveNode", "cdp_code": -32000, "cdp_kind": "gone"}
        task = asyncio.create_task(conn.call("Foo.bar", timeout_s=5))
        msg = await peer.read_json()
        await peer.send_json({"id": msg["id"], "error": {"code": -32601, "message": secret}})
        with pytest.raises(HandsError) as info:
            await task
        assert info.value.code == "internal" and info.value.detail["cdp_code"] == -32601
        assert secret not in str(info.value) and secret not in repr(info.value.detail)
        await conn.close(timeout_s=0.2)


def test_clasificacion_de_errores_cdp():
    assert classify_cdp_error({"code": -32000, "message": "Could not compute content quads."}) == "no_layout"
    assert classify_cdp_error({"code": -32000, "message": "Session with given id not found."}) == "gone"
    assert classify_cdp_error({"code": -32602, "message": "Invalid parameters"}) == "invalid_params"
    assert classify_cdp_error({"code": -32000, "message": "Otro"}) == "other"
    assert classify_cdp_error("raro") == "other"


async def test_cdp_eventos_suscripcion_y_espera():
    async with FakeWsServer() as server:
        conn, peer = await _cdp(server)
        received: list[tuple[dict, str | None]] = []
        ran: list[str] = []

        async def async_callback(params, session_id):
            ran.append(params["n"])

        unsubscribe = conn.on("Page.algo", lambda p, s: received.append((p, s)))
        conn.on("Page.algo", lambda p, s: 1 / 0)  # un callback roto no tumba al lector
        conn.on("Page.algo", async_callback)
        only_s2: list[dict] = []
        conn.on("Page.algo", lambda p, s: only_s2.append(p), session_id="S2")
        stream = conn.stream(("Page.algo", "Page.otro"), session_id="S1")
        await peer.send_json({"method": "Page.algo", "params": {"n": "1"}, "sessionId": "S1"})
        await peer.send_json({"method": "Page.otro", "params": {"n": "2"}, "sessionId": "S1"})
        await peer.send_frame(0x1, b"no es json")
        first = await stream.next(timeout_s=2)
        second = await stream.next(timeout_s=2)
        assert (first.name, first.params, first.session_id) == ("Page.algo", {"n": "1"}, "S1")
        assert (second.name, second.params) == ("Page.otro", {"n": "2"})
        stream.close()
        assert received == [({"n": "1"}, "S1")] and only_s2 == []
        await asyncio.sleep(0.05)
        assert ran == ["1"]
        unsubscribe()
        waiter = asyncio.create_task(conn.wait_for("Page.algo", lambda p: p["n"] == "4", timeout_s=2))
        await asyncio.sleep(0.05)
        for n in ("3", "4"):
            await peer.send_json({"method": "Page.algo", "params": {"n": n}})
        assert await waiter == {"n": "4"}
        assert len(received) == 1  # desuscrito
        with pytest.raises(HandsError) as info:
            await conn.wait_for("Page.nunca", timeout_s=0.1)
        assert info.value.code == "timeout"
        # El lector sigue vivo después de todo lo anterior.
        task = asyncio.create_task(conn.call("Sigue.vivo", timeout_s=2))
        msg = await peer.read_json()
        await peer.send_json({"id": msg["id"], "result": {}})
        assert await task == {}
        await conn.close(timeout_s=0.2)


async def test_cdp_plazo_y_cancelacion():
    async with FakeWsServer() as server:
        conn, peer = await _cdp(server)
        with pytest.raises(HandsError) as info:
            await conn.call("Lento.x", timeout_s=0.1)
        assert info.value.code == "timeout" and info.value.attempted is True
        late = await peer.read_json()
        assert conn._pending == {}
        await peer.send_json({"id": late["id"], "result": {"tarde": True}})  # se descarta
        task = asyncio.create_task(conn.call("Cancelada.x", timeout_s=5))
        await peer.read_json()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert conn._pending == {}
        with pytest.raises(HandsError) as info:
            await conn.call("Mal.plazo", timeout_s=0)
        assert info.value.code == "invalid_args"
        await conn.close(timeout_s=0.2)


async def test_cdp_close_falla_lo_pendiente_y_despierta_esperas():
    async with FakeWsServer() as server:
        conn, peer = await _cdp(server)
        closed_flags: list[bool] = []
        conn.on_close(lambda: closed_flags.append(True))
        pending = asyncio.create_task(conn.call("Pendiente.x", timeout_s=30))
        waiting = asyncio.create_task(conn.wait_for("Page.nunca", timeout_s=30))
        await peer.read_json()
        loop = asyncio.get_running_loop()
        start = loop.time()
        await conn.close(timeout_s=0.3)  # el servidor no contesta el cierre: acotado
        assert loop.time() - start < 3
        for task in (pending, waiting):
            with pytest.raises(HandsError) as info:
                await asyncio.wait_for(task, 2)
            assert info.value.code == "browser_unavailable"
        assert closed_flags == [True] and conn.closed
        with pytest.raises(HandsError) as info:
            await conn.call("Despues.x")
        assert info.value.code == "browser_unavailable" and info.value.attempted is False


async def test_cdp_caida_del_servidor():
    async with FakeWsServer() as server:
        conn, peer = await _cdp(server)
        pending = asyncio.create_task(conn.call("Pendiente.x", timeout_s=30))
        await peer.read_json()
        peer.writer.transport.abort()
        with pytest.raises(HandsError) as info:
            await asyncio.wait_for(pending, 3)
        assert info.value.code == "browser_unavailable" and info.value.attempted is True
        assert conn.closed
        await conn.close()


# --- guardián de envíos (lógica pura) ------------------------------------------------

EXT = frozenset({"https://example.com"})


@pytest.mark.parametrize("url, method, loopback, allowed, expected", [
    ("https://externo.example/api", "GET", True, frozenset(), True),
    ("https://externo.example/api", "head", True, frozenset(), True),
    ("https://externo.example/api", "OPTIONS", False, frozenset(), True),
    ("https://externo.example/api", "POST", True, frozenset(), False),
    ("https://externo.example/api", "PUT", True, frozenset(), False),
    ("https://externo.example/api", "DELETE", True, frozenset(), False),
    ("https://externo.example/api", "PATCH", True, frozenset(), False),
    ("data:text/plain,hola", "POST", False, frozenset(), True),
    ("blob:https://externo.example/1234", "POST", False, frozenset(), True),
    ("http://127.0.0.1:5000/enviar", "POST", True, frozenset(), True),
    ("http://127.0.0.1:5000/enviar", "POST", False, frozenset(), False),
    ("http://localhost:3000/x", "POST", True, frozenset(), True),
    ("http://127.0.0.2/x", "POST", True, frozenset(), True),
    ("http://[::1]:8080/x", "POST", True, frozenset(), True),
    ("http://[::ffff:127.0.0.1]/x", "POST", True, frozenset(), True),
    ("http://[::ffff:8.8.8.8]/x", "POST", True, frozenset(), False),
    ("http://localhost.example.com/x", "POST", True, frozenset(), False),
    ("https://example.com/form", "POST", False, EXT, True),
    ("https://EXAMPLE.com:443/form", "POST", False, EXT, True),
    ("http://example.com/form", "POST", False, EXT, False),
    ("https://sub.example.com/form", "POST", False, EXT, False),
    ("https://example.com:8443/form", "POST", False, EXT, False),
    ("chrome-extension://abc/x", "POST", True, frozenset(), False),
    ("::::", "POST", True, frozenset(), False),
    ("", "", True, frozenset(), False),
])
def test_decision_del_guardian(url, method, loopback, allowed, expected):
    assert submission_allowed(url, method, allow_loopback=loopback, allowed_origins=allowed) is expected


def test_origenes_normalizados():
    assert normalize_origin("HTTPS://Example.COM:443/x?y") == "https://example.com"
    assert normalize_origin("http://example.com:8080/") == "http://example.com:8080"
    assert normalize_origin("http://[::1]:80/") == "http://[::1]"
    assert normalize_origin("https://münchen.de/") == "https://xn--mnchen-3ya.de"
    assert normalize_origin("ftp://x.org/") is None
    assert normalize_origin("https:///sin-host") is None
    assert normalize_submit_policy(("https://example.com", "https://example.com/")) == EXT
    assert normalize_submit_policy(()) == frozenset()
    for bad in (("https://example.com/ruta",), ("*.example.com",), ("ftp://x.org",),
                ("https://u:p@example.com",), ("https://example.com?q=1",), "https://example.com"):
        with pytest.raises(HandsError) as info:
            normalize_submit_policy(bad)
        assert info.value.code == "invalid_args"


class _FakeConn:
    closed = False

    def __init__(self, fail: dict[str, list[HandsError]] | None = None, respond=None) -> None:
        self.calls: list[tuple[str, dict | None, str | None]] = []
        self.fail = fail or {}
        self.respond = respond
        self.tasks: list[asyncio.Task] = []

    async def call(self, method, params=None, *, session_id=None, timeout_s=None):
        self.calls.append((method, params, session_id))
        errors = self.fail.get(method)
        if errors:
            raise errors.pop(0)
        if self.respond is not None:
            result = self.respond(method, params or {}, session_id)
            if result is not None:
                return result
        return {}

    def spawn(self, coro):
        task = asyncio.get_running_loop().create_task(coro)
        self.tasks.append(task)
        return task

    async def close(self, *, timeout_s=None):
        self.closed = True

    def abort(self):
        self.closed = True


async def test_manejador_del_guardian_bloquea_registra_y_nunca_deja_pausado(tmp_path):
    browser = ShokoBrowser(profile_dir=str(tmp_path / "p"))
    conn = _FakeConn({"Fetch.continueRequest": [HandsError("timeout")]})
    browser._conn = conn
    post = {"requestId": "r1", "request": {"url": "https://externo.example/api?secreto=1", "method": "POST"}}
    await browser._on_request_paused(post, "S1")
    assert conn.calls == [("Fetch.failRequest", {"requestId": "r1", "errorReason": "BlockedByClient"}, "S1")]
    assert browser.blocked_submissions() == ({"origin": "https://externo.example", "method": "POST"},)
    get = {"requestId": "r2", "request": {"url": "https://externo.example/", "method": "GET"}}
    await browser._on_request_paused(get, "S1")
    # Un plazo vencido se reintenta una vez: la petición no queda pausada.
    assert [c[0] for c in conn.calls[1:]] == ["Fetch.continueRequest", "Fetch.continueRequest"]
    browser.set_submit_policy(("https://externo.example",))
    await browser._on_request_paused(dict(post, requestId="r3"), "S1")
    assert conn.calls[-1][0] == "Fetch.continueRequest"
    assert len(browser.blocked_submissions()) == 1
    assert browser._on_request_paused({"request": {}}, "S1") is None  # sin requestId: nada
    assert "externo" not in repr(browser)


async def test_guardian_fail_closed_si_no_se_arma(tmp_path):
    browser = ShokoBrowser(profile_dir=str(tmp_path / "p"))
    conn = _FakeConn({"Fetch.enable": [HandsError("internal"), HandsError("internal")]})
    browser._conn = conn
    page = {"sessionId": "SP", "waitingForDebugger": True,
            "targetInfo": {"targetId": "T1", "type": "page", "url": "about:blank"}}
    await browser._on_attached(page, None)
    session = browser._sessions["SP"]
    assert session.ready.result() is False and not session.guarded
    assert "Runtime.runIfWaitingForDebugger" not in [c[0] for c in conn.calls]  # se queda pausada
    worker = {"sessionId": "SW", "waitingForDebugger": True,
              "targetInfo": {"targetId": "T2", "type": "worker", "url": "http://127.0.0.1/w.js"}}
    await browser._on_attached(worker, "SP")
    assert conn.calls[-1] == ("Runtime.runIfWaitingForDebugger", None, "SW")
    frame = {"sessionId": "SO", "waitingForDebugger": True,
             "targetInfo": {"targetId": "T3", "type": "iframe", "url": "http://127.0.0.1/"}}
    await browser._on_attached(frame, "SP")
    assert browser._sessions["SO"].ready.result() is False  # segundo fallo inyectado
    assert ("Runtime.runIfWaitingForDebugger", None, "SO") not in conn.calls  # iframe pausado
    good = {"sessionId": "SG", "waitingForDebugger": True,
            "targetInfo": {"targetId": "T4", "type": "iframe", "url": "http://127.0.0.1/"}}
    await browser._on_attached(good, "SP")
    # Page se habilita ANTES de reanudar (diálogos de iframes y ventanas emergentes).
    assert [c[0] for c in conn.calls if c[2] == "SG"] == [
        "Fetch.enable", "Target.setAutoAttach", "Page.enable", "Runtime.runIfWaitingForDebugger"]
    assert browser._sessions["SG"].ready.result() is True
    with pytest.raises(HandsError) as info:
        await browser._ready_session("SP")
    assert info.value.code == "browser_unavailable" and info.value.detail["reason"] == "guard_failed"


async def test_dialogos_se_descartan(tmp_path):
    browser = ShokoBrowser(profile_dir=str(tmp_path / "p"))
    conn = _FakeConn()
    browser._conn = conn
    await browser._on_dialog({"type": "confirm", "message": "¿Borrar?"}, "S1")
    assert conn.calls == [("Page.handleJavaScriptDialog", {"accept": False}, "S1")]


# --- navegación, perfil y ejecutable ----------------------------------------------------


@pytest.mark.parametrize("url, code", [
    ("file:///C:/Windows/win.ini", "policy_denied"),
    ("javascript:alert(1)", "policy_denied"),
    ("chrome://settings", "policy_denied"),
    ("edge://settings", "policy_denied"),
    ("data:text/html,hola", "policy_denied"),
    ("about:config", "policy_denied"),
    ("https://u:p@example.com/", "policy_denied"),
    ("https://exa mple.com/", "invalid_args"),
    ("http:///sin-host", "invalid_args"),
    ("http://example.com:99999/", "invalid_args"),
    ("", "invalid_args"),
])
def test_urls_de_navegacion_rechazadas(url, code):
    with pytest.raises(HandsError) as info:
        validate_navigation_url(url)
    assert info.value.code == code


def test_urls_de_navegacion_permitidas():
    for url in ("https://example.com/a?b=1", "http://127.0.0.1:8000/", "about:blank"):
        assert validate_navigation_url(url) == url


def test_devtools_active_port():
    assert parse_devtools_active_port("9222\n/devtools/browser/abc-123\n") == (9222, "/devtools/browser/abc-123")
    for bad in ("abc\n/devtools/browser/x", "9222", "9222\n/devtools/page/x", "70000\n/devtools/browser/x",
                "9222\n/devtools/browser/../../x", ""):
        with pytest.raises(HandsError) as info:
            parse_devtools_active_port(bad)
        assert info.value.code == "browser_unavailable"


def test_perfil_dedicado(tmp_path):
    nuevo = tmp_path / "shoko-perfil"
    assert prepare_profile_dir(str(nuevo)) == str(nuevo)
    assert (nuevo / ".shoko-profile").is_file()
    assert prepare_profile_dir(str(nuevo)) == str(nuevo)  # idempotente
    vacio = tmp_path / "vacio"
    vacio.mkdir()
    prepare_profile_dir(str(vacio))
    assert (vacio / ".shoko-profile").is_file()
    ajeno = tmp_path / "ajeno"
    ajeno.mkdir()
    (ajeno / "Local State").write_text("{}", encoding="utf-8")
    with pytest.raises(HandsError) as info:
        prepare_profile_dir(str(ajeno))
    assert info.value.code == "policy_denied" and info.value.detail["reason"] == "not_shoko_profile"
    assert not (ajeno / ".shoko-profile").exists()
    archivo = tmp_path / "archivo"
    archivo.write_text("x", encoding="utf-8")
    with pytest.raises(HandsError):
        prepare_profile_dir(str(archivo))
    with pytest.raises(HandsError) as info:
        prepare_profile_dir("relativo/perfil")
    assert info.value.code == "invalid_args"


@pytest.mark.parametrize("parts, var", [
    (("Google", "Chrome", "User Data"), "LOCALAPPDATA"),
    (("Microsoft", "Edge", "User Data", "Default"), "LOCALAPPDATA"),
    (("Opera Software", "Opera GX Stable"), "APPDATA"),
    (("Programs", "Opera GX"), "LOCALAPPDATA"),
])
def test_perfil_dentro_de_un_navegador_instalado_se_rechaza(tmp_path, parts, var):
    root = tmp_path / "raiz"
    target = root.joinpath(*parts)
    with pytest.raises(HandsError) as info:
        prepare_profile_dir(str(target), environ={var: str(root)})
    assert info.value.code == "policy_denied" and info.value.detail["reason"] == "browser_user_data"
    assert not target.exists()


def test_ejecutables_candidatos_y_descubrimiento():
    env = {"ProgramFiles(x86)": os.path.join("R", "x86"), "ProgramW6432": os.path.join("R", "x64")}
    candidates = candidate_executables(env)
    edge86 = os.path.join("R", "x86", "Microsoft", "Edge", "Application", "msedge.exe")
    edge64 = os.path.join("R", "x64", "Microsoft", "Edge", "Application", "msedge.exe")
    chrome64 = os.path.join("R", "x64", "Google", "Chrome", "Application", "chrome.exe")
    chrome86 = os.path.join("R", "x86", "Google", "Chrome", "Application", "chrome.exe")
    assert candidates == (edge86, edge64, chrome64, chrome86)
    assert all(os.path.basename(c) in ("msedge.exe", "chrome.exe") for c in candidates)
    assert discover_executable(env, is_file=lambda p: p in {chrome64, edge64}) == edge64
    assert discover_executable(env, is_file=lambda p: p == chrome86) == chrome86
    assert discover_executable(env, is_file=lambda p: "opera" in p.lower()) is None
    assert discover_executable(env, is_file=lambda p: False) is None


def test_ejecutable_explicito(tmp_path):
    edge = tmp_path / "msedge.exe"
    edge.write_bytes(b"")
    assert validate_executable(str(edge)) == str(edge)
    opera = tmp_path / "opera.exe"
    opera.write_bytes(b"")
    with pytest.raises(HandsError) as info:
        validate_executable(str(opera))
    assert info.value.code == "policy_denied"
    with pytest.raises(HandsError) as info:
        validate_executable(str(tmp_path / "falta" / "chrome.exe"))
    assert info.value.code == "browser_unavailable"
    with pytest.raises(HandsError) as info:
        validate_executable("msedge.exe")
    assert info.value.code == "invalid_args"


def test_argumentos_de_lanzamiento():
    args = build_launch_args("C:/x/msedge.exe", "C:/perfil", headless=False)
    for flag in ("--user-data-dir=C:/perfil", "--remote-debugging-port=0", "--no-first-run",
                 "--no-default-browser-check", "--disable-sync", "--new-window", "--enable-automation"):
        assert flag in args
    assert args[0] == "C:/x/msedge.exe" and args[-1] == "about:blank"
    assert not any(a.startswith("--headless") for a in args)
    assert not any("remote-allow-origins" in a or "remote-debugging-address" in a for a in args)
    assert "--headless=new" in build_launch_args("C:/x/msedge.exe", "C:/perfil", headless=True)


# --- descargas -------------------------------------------------------------------------


@pytest.mark.parametrize("raw, expected", [
    ("informe.txt", "informe.txt"),
    ("../../Windows/evil.exe", "evil.exe"),
    ("..\\..\\evil.bat", "evil.bat"),
    ('a<b>:"c|d?e*.txt', "a_b___c_d_e_.txt"),
    ("CON.txt", "_CON.txt"),
    ("lpt1", "_lpt1"),
    ("con", "_con"),
    ("informe\u202etxt.exe", "informetxt.exe"),
    ("a\x00b\nc.txt", "a_b_c.txt"),
    ("", "descarga"),
    ("...", "descarga"),
    ("  archivo.pdf. . ", "archivo.pdf"),
    # Extensiones que el shell de Windows interpreta: sufijo neutro (regresi\u00f3n de la revisi\u00f3n).
    ("biblio.library-ms", "biblio.library-ms.download"),
    ("busca.search-ms", "busca.search-ms.download"),
    ("conector.searchConnector-ms", "conector.searchConnector-ms.download"),
    ("tema.theme", "tema.theme.download"),
    ("tema.themepack", "tema.themepack.download"),
    ("tema.desktopthemepack", "tema.desktopthemepack.download"),
    ("ajuste.settingcontent-ms", "ajuste.settingcontent-ms.download"),
    ("app.appref-ms", "app.appref-ms.download"),
    ("app.application", "app.application.download"),
    ("acceso.lnk", "acceso.lnk.download"),
    ("atajo.URL", "atajo.URL.download"),
    ("icono.scf", "icono.scf.download"),
    ("sitio.website", "sitio.website.download"),
    ("x.{20D04FE0-3AEA-1069-A2D8-08002B30309D}", "x.{20D04FE0-3AEA-1069-A2D8-08002B30309D}.download"),
    ("acceso.lnk. . ", "acceso.lnk.download"),
    ("desktop.ini", "_desktop.ini"),
    ("Thumbs.db", "_Thumbs.db"),
    ("informe.library-ms.txt", "informe.library-ms.txt"),
])
def test_nombres_de_descarga_saneados(raw, expected):
    assert sanitize_download_name(raw) == expected


def test_nombre_largo_conserva_extension():
    name = sanitize_download_name("x" * 300 + ".pdf")
    assert len(name) <= 150 and name.endswith(".pdf")
    neutral = sanitize_download_name("x" * 300 + ".lnk")
    assert len(neutral) <= 150 and neutral.endswith(".lnk.download")


def test_nombres_de_colision():
    assert collision_name("informe.txt", 2) == "informe (2).txt"
    assert collision_name("archivo.tar.gz", 3) == "archivo.tar (3).gz"
    assert collision_name(".bashrc", 2) == ".bashrc (2)"
    assert collision_name("archivo", 4) == "archivo (4)"


def test_reserva_sin_sobrescribir(tmp_path):
    (tmp_path / "informe.txt").write_text("original", encoding="utf-8")
    path, renamed = reserve_destination(str(tmp_path), "informe.txt")
    assert Path(path).name == "informe (2).txt" and renamed
    path3, renamed3 = reserve_destination(str(tmp_path), "informe.txt")
    assert Path(path3).name == "informe (3).txt" and renamed3
    fresh, renamed_fresh = reserve_destination(str(tmp_path), "nuevo.bin")
    assert Path(fresh).name == "nuevo.bin" and not renamed_fresh
    assert (tmp_path / "informe.txt").read_text(encoding="utf-8") == "original"
    with pytest.raises(HandsError) as info:
        reserve_destination(str(tmp_path), "informe.txt", max_tries=3)
    assert info.value.code == "collision"


def test_mover_descarga_con_colision_y_hash(tmp_path):
    dest = tmp_path / "destino"
    dest.mkdir()
    (dest / "informe.txt").write_bytes(b"previo")
    temp = dest / ".shoko-descarga-x"
    temp.mkdir()
    body = b"contenido descargado"
    (temp / "guid-1").write_bytes(body)
    final, renamed = browser_mod._move_download(str(temp / "guid-1"), str(temp), str(dest), "../informe.txt")
    assert Path(final).name == "informe (2).txt" and renamed
    assert Path(final).read_bytes() == body and (dest / "informe.txt").read_bytes() == b"previo"
    assert browser_mod._hash_file(final) == (len(body), hashlib.sha256(body).hexdigest())
    assert not (temp / "guid-1").exists()
    with pytest.raises(HandsError) as info:  # fuera de la carpeta temporal: se rechaza
        browser_mod._move_download(str(dest / "informe.txt"), str(temp), str(dest), "x.txt")
    assert info.value.code == "io_error"


# --- campos sensibles, teclas, geometría ------------------------------------------------


@pytest.mark.parametrize("kwargs, expected", [
    ({"tag": "input", "input_type": "password"}, "password"),
    ({"tag": "input", "input_type": "PASSWORD"}, "password"),
    ({"tag": "input", "autocomplete": "section-a current-password"}, "password"),
    ({"tag": "input", "autocomplete": "new-password"}, "password"),
    ({"tag": "input", "autocomplete": "one-time-code"}, "one_time_code"),
    ({"tag": "input", "autocomplete": "cc-number"}, "payment"),
    ({"tag": "select", "autocomplete": "shipping cc-exp-month"}, "payment"),
    ({"tag": "input", "name_attr": "user_password"}, "sensitive_name"),
    ({"tag": "input", "id_attr": "cvv"}, "sensitive_name"),
    ({"tag": "input", "label": "Número de tarjeta"}, "sensitive_name"),
    ({"tag": "input", "label": "Contraseña"}, "sensitive_name"),
    ({"tag": "input", "label": "PIN"}, "sensitive_name"),
    ({"tag": "input", "label": "Código de verificación"}, "sensitive_name"),
    ({"tag": "input", "name_attr": "nombre", "label": "Nombre"}, None),
    ({"tag": "input", "label": "Buscar"}, None),
    ({"tag": "input", "label": "Palabra clave"}, None),
    ({"tag": "input", "name_attr": "shipping_address"}, None),
    ({"tag": "input", "id_attr": "spinner"}, None),
    ({"tag": "textarea", "autocomplete": "off"}, None),
])
def test_campos_sensibles(kwargs, expected):
    assert classify_sensitive_field(**kwargs) == expected


@pytest.mark.parametrize("label", [
    "Tarjeta", "Número de la tarjeta", "Número de tarjeta", "No. de tarjeta", "Tarjeta de débito",
    "Tarjetahabiente", "NIP", "Clave", "Clave:", "Clave dinámica", "Clave de acceso", "Clave secreta",
    "Token", "Token de seguridad", "CLABE", "CLABE interbancaria", "Clave interbancaria", "Card no.",
    "Card number", "Passphrase", "Security PIN", "Código SMS", "Código de acceso", "CVV/CVC", "CVC2",
    "Cardholder name",
])
def test_etiquetas_sensibles_de_mexico_y_espana(label):
    # Regresión de la revisión: estas etiquetas (text sin autocomplete) se llenaban y se exponían.
    assert classify_sensitive_field(tag="input", input_type="text", label=label) == "sensitive_name"


@pytest.mark.parametrize("label", [
    "Código postal", "Palabra clave", "Clave del producto", "Clave de rastreo", "Nombre", "Descripción",
    "Snippet", "Spinner", "Pinterest", "Apellido", "Correo", "Teléfono", "Código de país",
])
def test_etiquetas_comunes_no_son_sensibles(label):
    assert classify_sensitive_field(tag="input", input_type="text", label=label) is None


def test_teclas_permitidas():
    assert normalize_key("enter") == "Enter" and normalize_key("ESC") == "Escape"
    assert normalize_key("ArrowDown") == "ArrowDown" and normalize_key("up") == "ArrowUp"
    for bad in ("F5", "a", "ctrl+w", "", None):
        with pytest.raises(HandsError) as info:
            normalize_key(bad)
        assert info.value.code == "invalid_args"


def test_punto_de_clic():
    square = [10, 10, 30, 10, 30, 30, 10, 30]
    assert clickable_point([square], 100, 100) == (20, 20)
    assert clickable_point([[200, 200, 220, 200, 220, 220, 200, 220]], 100, 100) is None
    assert clickable_point([[0, 0, 0, 0, 0, 0, 0, 0], square], 100, 100) == (20, 20)
    half = clickable_point([[90, 10, 110, 10, 110, 30, 90, 30]], 100, 100)
    assert half == (95, 20)
    assert clickable_point([], 100, 100) is None


def test_dimensiones_png():
    header = b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + struct.pack(">II", 640, 360) + b"\x08\x06\x00\x00\x00"
    assert png_dimensions(header) == (640, 360)
    with pytest.raises(HandsError) as info:
        png_dimensions(b"GIF89a" + b"\x00" * 30)
    assert info.value.code == "verification_failed"


def test_solo_los_campos_pueden_ser_sensibles():
    assert browser_mod._is_field("input", {}) and browser_mod._is_field("select", {})
    assert browser_mod._is_field("div", {"contenteditable": ""})
    assert browser_mod._is_field("div", {"contenteditable": "plaintext-only"})
    assert not browser_mod._is_field("div", {"contenteditable": "false"})
    assert not browser_mod._is_field("a", {"href": "/olvido"})


async def test_borrado_acotado_de_la_carpeta_temporal(tmp_path):
    temp = tmp_path / ".shoko-descarga-x"
    (temp / "sub").mkdir(parents=True)
    (temp / "sub" / "parcial").write_bytes(b"x")
    assert await browser_mod._remove_tree_bounded(str(temp)) is True
    assert not temp.exists()
    assert await browser_mod._remove_tree_bounded(str(tmp_path / "no-existe")) is True


async def test_proceso_lanzado_tras_cancelar_se_mata():
    class FakeProc:
        killed = waited = False

        def kill(self):
            self.killed = True

        def wait(self, timeout=None):
            self.waited = True
            return 0

    loop = asyncio.get_running_loop()
    proc = FakeProc()
    future = loop.create_future()
    future.add_done_callback(browser_mod._kill_launched)
    future.set_result(proc)
    await asyncio.sleep(0.05)
    for _ in range(50):
        if proc.waited:
            break
        await asyncio.sleep(0.02)
    assert proc.killed and proc.waited
    failed = loop.create_future()
    failed.add_done_callback(browser_mod._kill_launched)
    failed.set_exception(HandsError("browser_unavailable"))
    await asyncio.sleep(0)
    failed.exception()  # recuperada: sin avisos


class _FakeEvents:
    def __init__(self, items):
        self.items = list(items)

    async def next(self, *, timeout_s):
        if not self.items:
            raise HandsError("timeout")
        return self.items.pop(0)


async def test_asentar_descargas_deniega_cancela_y_espera_la_confirmacion():
    from asuna.hands.cdp.client import CdpEvent

    conn = _FakeConn()
    downloads = {"g1": {"url": "u1", "name": "a", "state": "inProgress"},
                 "g0": {"url": "u0", "name": "b", "state": "completed"}}
    # Una descarga que la página inició tarde ya está en el búfer: también se cancela.
    events = _FakeEvents([
        CdpEvent("Browser.downloadWillBegin", {"guid": "tarde", "url": "u2", "suggestedFilename": "x"}, None),
        CdpEvent("Browser.downloadProgress", {"guid": "otro", "state": "canceled"}, None),
    ])
    confirm = [CdpEvent("Browser.downloadProgress", {"guid": "g1", "state": "canceled"}, None),
               CdpEvent("Browser.downloadProgress", {"guid": "tarde", "state": "canceled"}, None)]

    async def next_after_drain(*, timeout_s):
        if events.items:
            return events.items.pop(0)
        if timeout_s == 0:
            raise HandsError("timeout")
        if not confirm:
            raise HandsError("timeout")
        return confirm.pop(0)

    events.next = next_after_drain
    await ShokoBrowser._settle_downloads(conn, events, downloads)
    assert conn.calls[0] == ("Browser.setDownloadBehavior", {"behavior": "deny"}, None)
    assert sorted(c[1]["guid"] for c in conn.calls[1:]) == ["g1", "tarde"]
    assert all(c[0] == "Browser.cancelDownload" for c in conn.calls[1:])
    assert downloads["g1"]["state"] == downloads["tarde"]["state"] == "canceled"
    silent = _FakeConn()
    await ShokoBrowser._settle_downloads(silent, _FakeEvents([]), {"g3": {"url": "", "name": "", "state": "inProgress"}})
    assert [c[0] for c in silent.calls] == ["Browser.setDownloadBehavior", "Browser.cancelDownload"]  # no cuelga
    closed = _FakeConn()
    closed.closed = True
    await ShokoBrowser._settle_downloads(closed, _FakeEvents([]), {})
    assert closed.calls == []


def test_comparacion_de_texto_escrito():
    assert browser_mod._same_text("a\nb", "a\r\nb", rich=False)
    assert not browser_mod._same_text("ab", "a\nb", rich=False)
    assert browser_mod._same_text("hola\u00a0mundo\n", "hola mundo", rich=True)


# --- ShokoBrowser sin navegador ------------------------------------------------------------


def test_cumple_el_puerto_del_navegador(tmp_path):
    import inspect

    from asuna.hands.ports import BrowserPort

    browser = ShokoBrowser(profile_dir=str(tmp_path / "p"))
    assert isinstance(browser, BrowserPort)
    for name in ("ensure", "tabs", "navigate", "snapshot", "click", "fill", "select_option", "press",
                 "read_text", "download", "screenshot", "detach", "close"):
        assert inspect.iscoroutinefunction(getattr(ShokoBrowser, name)), name
        port_params = list(inspect.signature(getattr(BrowserPort, name)).parameters)
        own_params = list(inspect.signature(getattr(ShokoBrowser, name)).parameters)
        assert own_params == port_params, name


async def test_acciones_sin_conexion_fallan_cerrado(tmp_path):
    browser = ShokoBrowser(profile_dir=str(tmp_path / "perfil-secreto"), headless=True)
    assert "perfil-secreto" not in repr(browser)
    for call in (lambda: browser.click("w1.1"), lambda: browser.fill("w1.1", "x"),
                 lambda: browser.snapshot(), lambda: browser.read_text(), lambda: browser.tabs(),
                 lambda: browser.press("Enter"), lambda: browser.screenshot(),
                 lambda: browser.select_option("w1.1", "a"),
                 lambda: browser.navigate("https://example.com/")):
        with pytest.raises(HandsError) as info:
            await call()
        assert info.value.code == "browser_unavailable" and info.value.attempted is False
    with pytest.raises(HandsError) as info:
        await browser.navigate("file:///C:/x")
    assert info.value.code == "policy_denied"
    with pytest.raises(HandsError) as info:
        await browser.download(dest_dir=str(tmp_path), ref="w1.1", url="https://example.com/")
    assert info.value.code == "invalid_args"
    await browser.detach()
    await browser.close()  # sin nada que cerrar: no falla
    assert not (tmp_path / "perfil-secreto").exists()  # ni close() ni __init__ crean el perfil
    with pytest.raises(HandsError):
        ShokoBrowser(profile_dir="")


@pytest.mark.skipif(os.name == "nt", reason="en Windows el navegador sí existe")
async def test_fuera_de_windows_falla_cerrado(tmp_path):
    browser = ShokoBrowser(profile_dir=str(tmp_path / "p"), headless=True)
    with pytest.raises(HandsError) as info:
        await browser.ensure()
    assert info.value.code == "unavailable_platform"


@pytest.mark.skipif(os.name != "nt", reason="solo Windows; otras plataformas fallan cerrado")
async def test_ensure_rechaza_antes_de_lanzar(tmp_path, monkeypatch):
    def no_launch(args):
        raise AssertionError("no debe lanzar ningún proceso")

    monkeypatch.setattr(browser_mod, "_popen", no_launch)
    ajeno = tmp_path / "ajeno"
    ajeno.mkdir()
    (ajeno / "Preferences").write_text("{}", encoding="utf-8")
    with pytest.raises(HandsError) as info:
        await ShokoBrowser(profile_dir=str(ajeno), headless=True).ensure()
    assert info.value.code == "policy_denied"
    opera = tmp_path / "opera.exe"
    opera.write_bytes(b"")
    with pytest.raises(HandsError) as info:
        await ShokoBrowser(profile_dir=str(tmp_path / "p"), executable=str(opera), headless=True).ensure()
    assert info.value.code == "policy_denied"


async def test_revalidacion_de_refs_desconocidas(tmp_path):
    browser = ShokoBrowser(profile_dir=str(tmp_path / "p"))
    browser._conn = _FakeConn()
    with pytest.raises(HandsError) as info:
        await browser._revalidate("w9.9")
    assert info.value.code == "not_found"
    with pytest.raises(HandsError) as info:
        await browser._revalidate("")
    assert info.value.code == "invalid_args"


# --- regresiones de la revisión ---------------------------------------------------------------
#
# Cada prueba nombra el defecto confirmado que cubre. Las que solo se
# reproducen con Edge real viven en test_hands_cdp_live.py.


class _FakeProc:
    """Proceso falso: su pid nunca es real (múltiplo de 4 fuera de rango)."""

    pid = 4_294_967_292

    def __init__(self, log: list | None = None) -> None:
        self.log = log if log is not None else []
        self.returncode = None

    def poll(self):
        return self.returncode

    def kill(self):
        self.log.append("kill")
        self.returncode = 1

    def wait(self, timeout=None):
        self.log.append("wait")
        return self.returncode


@pytest.fixture
def _sin_procesos_reales(monkeypatch):
    # Con procesos falsos, jamás se abre ni se barre un proceso real del sistema.
    monkeypatch.setattr(browser_mod, "_win_open_browser_process", lambda pid: None)


async def _until(predicate, timeout_s: float = 3.0) -> None:
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout_s
    while not predicate():
        if loop.time() > end:
            raise AssertionError("la condición no se cumplió a tiempo")
        await asyncio.sleep(0.01)


def _responder(received: list, peers: asyncio.Queue):
    """Servidor CDP falso: contesta {} a cada comando y los anota."""

    async def handler(peer: Peer) -> None:
        await peers.put(peer)
        with contextlib.suppress(Exception):
            while True:
                _fin, opcode, _masked, payload = await peer.read_frame()
                if opcode == 0x8:
                    received.append({"method": "#cierre"})
                    return
                message = json.loads(payload.decode("utf-8"))
                received.append(message)
                await peer.send_json({"id": message["id"], "result": {}})

    return handler


def _paused_event(request_id: str, url: str, session: str, body_len: int) -> bytes:
    return ('{"method":"Fetch.requestPaused","params":{"requestId":"%s","request":{"url":%s,'
            '"method":"POST","headers":{},"postData":"%s","hasPostData":true},"frameId":"F1",'
            '"resourceType":"Fetch"},"sessionId":"%s"}' % (request_id, json.dumps(url), "x" * body_len,
                                                          session)).encode("utf-8")


async def test_ws_mensaje_enorme_se_descarta_sin_cerrar():
    # Defecto 1: un mensaje > límite cerraba con 1009 (y soltaba el guardián).
    big = b'{"method":"Fetch.requestPaused","params":{"requestId":"r1"' + b"x" * 40_000 + b'},"sessionId":"S9"}'

    async def sender(peer: Peer) -> None:
        await peer.send_frame(0x1, big)  # una sola trama
        await peer.send_frame(0x1, big[:500], fin=False)  # fragmentado: cruza el límite a mitad
        await peer.send_frame(0x0, big[500:], fin=True)
        await peer.send_frame(0x1, b"normal")
        await peer.done.wait()

    async with FakeWsServer(sender) as server:
        ws = await ws_mod.connect(server.url, timeout_s=5, max_message_bytes=1000, skip_limit_bytes=100_000)
        for _ in range(2):
            message = await ws.recv()
            assert isinstance(message, OversizedMessage) and message.size == len(big)
            assert message.head == big[:ws_mod.HEAD_KEEP_BYTES] and message.tail == big[-ws_mod.TAIL_KEEP_BYTES:]
            assert "xxxx" not in repr(message)
        assert await ws.recv() == "normal" and not ws.closed
        ws.abort()


async def test_ws_sobre_el_tope_avisa_antes_de_enviar_el_cierre():
    # Defecto 1: el dueño debe poder terminar el navegador ANTES de que este lado cierre.
    order: list = []

    async def big(peer: Peer) -> None:
        await peer.send_frame(0x1, b"a" * 5000)
        _fin, opcode, _masked, payload = await peer.read_frame()
        order.append(("cierre", opcode, struct.unpack("!H", payload[:2])[0]))

    async with FakeWsServer(big) as server:
        ws = await ws_mod.connect(server.url, timeout_s=5, max_message_bytes=100, skip_limit_bytes=1000)
        ws.before_fail = lambda reason: order.append(("aviso", reason))
        with pytest.raises(WebSocketClosed) as info:
            await ws.recv()
        assert info.value.close_code == 1009
        await _until(lambda: len(order) == 2)
    assert order == [("aviso", "message_too_big"), ("cierre", 0x8, 1009)]


async def test_cdp_respuesta_enorme_falla_solo_su_llamada():
    # Defecto 1: DOM.describeNode de un atributo de 33 MiB tiraba la conexión.
    async with FakeWsServer() as server:
        conn = await CdpConnection.connect(server.url, timeout_s=5, max_message_bytes=1000,
                                           skip_limit_bytes=1_000_000)
        peer = await asyncio.wait_for(server.peers.get(), 2)
        task = asyncio.create_task(conn.call("DOM.describeNode", timeout_s=5))
        message = await peer.read_json()
        secret = "atributo-enorme-" * 500
        await peer.send_json({"id": message["id"], "result": {"node": {"attributes": ["data-x", secret]}}})
        with pytest.raises(HandsError) as info:
            await task
        assert info.value.code == "internal" and info.value.detail["reason"] == "message_too_big"
        assert "atributo-enorme" not in repr(info.value.detail) + str(info.value)
        task = asyncio.create_task(conn.call("Sigue.vivo", timeout_s=5))
        message = await peer.read_json()
        await peer.send_json({"id": message["id"], "result": {"ok": 1}})
        assert await task == {"ok": 1} and not conn.closed
        await conn.close(timeout_s=0.2)


async def test_cdp_evento_enorme_llega_identificado():
    async with FakeWsServer() as server:
        conn = await CdpConnection.connect(server.url, timeout_s=5, max_message_bytes=1000,
                                           skip_limit_bytes=1_000_000)
        peer = await asyncio.wait_for(server.peers.get(), 2)
        got: list = []
        conn.on(OVERSIZED_EVENT, lambda params, session: got.append((params, session)))
        payload = _paused_event("interception-job-7.0", "http://127.0.0.1:9/grande", "ABC123", 5000)
        await peer.send_frame(0x1, payload)
        await _until(lambda: got)
        (params, session), = got
        assert session == "ABC123" and params["method"] == "Fetch.requestPaused" and params["size"] == len(payload)
        assert parse_oversized_request(params["head"]) == ("interception-job-7.0", "http://127.0.0.1:9/grande", "POST")
        assert not conn.closed
        await conn.close(timeout_s=0.2)
    assert parse_oversized_request('{"method":"Fetch.requestPaused","params":{"requestId":"j1"') == ("j1", "", "")
    assert parse_oversized_request("basura") == (None, "", "")


async def test_cdp_perdida_avisa_una_vez_y_nunca_tras_close():
    async with FakeWsServer() as server:
        conn, peer = await _cdp(server)
        lost: list = []
        conn.on_lost(lost.append)
        peer.writer.transport.abort()
        await _until(lambda: conn.closed)
        assert lost == ["abnormal"] and conn.lost_reason == "abnormal"
        own, _peer = await _cdp(server)
        own_lost: list = []
        own.on_lost(own_lost.append)
        await own.close(timeout_s=0.2)
        assert own_lost == [] and own.lost_reason is None


async def test_perdida_del_guardian_termina_el_navegador_propio(tmp_path, _sin_procesos_reales):
    # Defecto 1 (red de seguridad): conexión perdida → navegador propio terminado YA.
    browser = ShokoBrowser(profile_dir=str(tmp_path / "p"))
    conn = _FakeConn()
    proc = _FakeProc()
    browser._conn, browser._proc = conn, proc
    browser._on_conn_lost(_FakeConn(), "abnormal")  # una conexión vieja no toca nada
    assert proc.log == [] and browser.guard_failures() == ()
    browser._on_conn_lost(conn, "message_too_big")
    assert proc.log[0] == "kill"
    assert browser.guard_failures() == ({"reason": "message_too_big", "browser_killed": True},)
    conn.closed = True
    for call in (lambda: browser.snapshot(), lambda: browser.fill("w1.1", "x"), lambda: browser.press("Enter")):
        with pytest.raises(HandsError) as info:
            await call()
        assert info.value.code == "browser_unavailable" and info.value.detail["reason"] == "guard_lost"
        assert info.value.attempted is False
    await browser._wait_reaper()
    assert "wait" in proc.log  # el barrido esperó su salida (en un hilo)


async def test_navegador_reutilizado_sin_pid_se_cierra_por_su_puerto(tmp_path, monkeypatch):
    # Defecto 1: sin handle ni pid del navegador reutilizado, igual se cierra
    # (reconexión por DevToolsActivePort, con la verificación de dueño).
    browser = ShokoBrowser(profile_dir=str(tmp_path / "p"))
    browser._profile = str(tmp_path / "p")
    conn = _FakeConn()
    reconnected = _FakeConn()
    browser._conn = conn

    async def reuse(profile):
        return reconnected

    monkeypatch.setattr(browser, "_try_reuse", reuse)
    browser._on_conn_lost(conn, "abnormal")
    assert browser.guard_failures() == ({"reason": "abnormal", "browser_killed": False},)
    await browser._wait_reaper()
    assert reconnected.calls == [("Browser.close", None, None)] and reconnected.closed


async def test_post_enorme_se_bloquea_sin_tirar_la_conexion(tmp_path):
    # Defecto 1: un POST de 40 MiB salía porque su Fetch.requestPaused tiraba la conexión.
    received: list = []
    peers: asyncio.Queue = asyncio.Queue()
    async with FakeWsServer(_responder(received, peers)) as server:
        conn = await CdpConnection.connect(server.url, timeout_s=5, max_message_bytes=2000,
                                           skip_limit_bytes=10_000_000)
        peer = await asyncio.wait_for(peers.get(), 2)
        browser = ShokoBrowser(profile_dir=str(tmp_path / "p"), allow_loopback_submit=False)
        await browser._setup_connection(conn)
        await peer.send_frame(0x1, _paused_event("job-1.0", "https://externo.example/api?secreto=1", "S1", 50_000))
        await _until(lambda: any(m.get("method") == "Fetch.failRequest" for m in received))
        fail = [m for m in received if m.get("method") == "Fetch.failRequest"]
        assert [(m["params"], m.get("sessionId")) for m in fail] == [
            ({"requestId": "job-1.0", "errorReason": "BlockedByClient"}, "S1")]
        assert browser.blocked_submissions() == ({"origin": "https://externo.example", "method": "POST"},)
        # Un origen autorizado por el usuario pasa aunque el mensaje sea enorme.
        browser.set_submit_policy(("https://externo.example",))
        await peer.send_frame(0x1, _paused_event("job-2.0", "https://externo.example/subir", "S1", 50_000))
        await _until(lambda: any(m.get("method") == "Fetch.continueRequest" for m in received))
        assert not conn.closed and browser.guard_failures() == ()
        assert "secreto" not in repr(browser.blocked_submissions())
        await conn.close(timeout_s=0.2)


async def test_mensaje_fatal_termina_el_navegador_antes_de_soltar_el_guardian(tmp_path, _sin_procesos_reales):
    # Defecto 1: por encima del tope de descarte, el navegador muere ANTES del cierre.
    received: list = []
    peers: asyncio.Queue = asyncio.Queue()
    order: list = []
    async with FakeWsServer(_responder(received, peers)) as server:
        conn = await CdpConnection.connect(server.url, timeout_s=5, max_message_bytes=1000,
                                           skip_limit_bytes=5000)
        peer = await asyncio.wait_for(peers.get(), 2)
        browser = ShokoBrowser(profile_dir=str(tmp_path / "p"))
        browser._proc = _FakeProc(order)
        await browser._setup_connection(conn)
        received.clear()
        await peer.send_frame(0x1, b"{" + b"x" * 10_000)
        await _until(lambda: conn.closed and any(m.get("method") == "#cierre" for m in received))
        order.append("cierre-visto-por-el-servidor")
        assert order[0] == "kill" and order.index("kill") < order.index("cierre-visto-por-el-servidor")
        assert browser.guard_failures()[0] == {"reason": "message_too_big", "browser_killed": True}
        await browser._wait_reaper()


@pytest.mark.parametrize("state, lock, expected", [
    ({"owned": True, "focused": True, "target": {"tag": "input", "type": "text"}}, True, None),
    ({"missing": True}, True, "guard_lost"),
    (None, True, "guard_lost"),
    ({"owned": False, "focused": True}, True, "guard_lost"),
    ({"owned": True, "focused": True, "moved": 1, "blocked": 1}, True, "focus_moved"),
    ({"owned": True, "focused": False}, True, "focus_moved"),
    ({"owned": True, "focused": True, "elsewhere": 2}, True, "input_elsewhere"),
    ({"owned": True, "focused": True, "sens": True}, True, "sensitive_changed"),
    ({"owned": True, "focused": False, "moved": 3, "sens": True}, False, "sensitive_changed"),
    ({"owned": True, "focused": False, "moved": 3}, False, None),  # Tab, flechas: moverse es lo esperado
    ({"owned": True, "focused": False, "elsewhere": 1}, False, "input_elsewhere"),
    ({"owned": True, "focused": True, "target": {"tag": "input", "type": "password"}}, True, "target_sensitive"),
    ({"owned": True, "focused": True, "target": {"tag": "input", "ac": "one-time-code"}}, True, "target_sensitive"),
])
def test_problemas_del_vigia(state, lock, expected):
    assert guard_problem(state, lock=lock) == expected


def test_trozos_de_texto():
    assert split_text_chunks("abcdefghij", 4) == ["abcd", "efgh", "ij"]
    assert split_text_chunks("abc\r\ndef", 4) == ["abc\r\n", "def"]  # nunca parte «\r\n»
    assert split_text_chunks("", 8) == []
    text = "Hola Shoko ñandú 😀 línea\r\notra " * 20
    assert "".join(split_text_chunks(text)) == text
    assert max(len(c) for c in split_text_chunks(text)) <= browser_mod.FILL_CHUNK_CHARS + 1
    long_text = "x" * browser_mod.FILL_MAX_CHARS  # un texto largo no se vuelve miles de inserciones
    chunks = split_text_chunks(long_text)
    assert "".join(chunks) == long_text and len(chunks) <= browser_mod.FILL_MAX_CHUNKS


def _fake_resolved(backend_id: int = 42) -> "browser_mod._Resolved":
    ref = browser_mod._Ref(ref="w1.1", epoch=1, tab_id="T1", nav_id="L1", backend_id=backend_id,
                           role="textbox", name="Nombre")
    return browser_mod._Resolved(ref, "S1", "F1", 7, "OBJ", "g1")


def _drive_fill(browser: ShokoBrowser, monkeypatch, checks: list) -> None:
    async def revalidate(ref):
        return _fake_resolved()

    async def sensitivity(sid, **kwargs):
        return None, "input", "text"

    async def main_frame(sid):
        return "F1", "L1", "http://127.0.0.1/"

    async def deep_ok(resolved):
        return None

    ok = {"owned": True, "focused": True, "target": {"tag": "input", "type": "text"}}

    async def call_fn(sid, obj, declaration, *args):
        if declaration is browser_mod._FN_FIELD_STATE:
            return {"tag": "input", "value": ""}
        if declaration is browser_mod._FN_PREPARE:
            return "selected"
        if declaration is browser_mod._FN_GUARD_ARM:
            return ok
        if declaration is browser_mod._FN_GUARD_CHECK:
            return checks.pop(0) if checks else ok
        raise AssertionError("función inesperada")

    for name, fn in (("_revalidate", revalidate), ("_sensitivity", sensitivity), ("_main_frame", main_frame),
                     ("_expect_deep_focus", deep_ok), ("_call_fn", call_fn)):
        monkeypatch.setattr(browser, name, fn)


async def test_fill_se_detiene_en_cuanto_la_pagina_desvia_el_foco(tmp_path, monkeypatch):
    # Defecto 2: el texto entero entraba en la contraseña; ahora va en trozos y
    # se corta en el primer desvío, con attempted=True y un código de fallo.
    browser = ShokoBrowser(profile_dir=str(tmp_path / "p"))
    conn = _FakeConn()
    browser._conn = conn
    ok = {"owned": True, "focused": True, "target": {"tag": "input", "type": "text"}}
    moved = dict(ok, moved=1, blocked=1)
    _drive_fill(browser, monkeypatch, [ok, ok, moved])
    with pytest.raises(HandsError) as info:
        await browser.fill("w1.1", "texto-de-shoko-" * 10)
    assert info.value.code == "verification_failed" and info.value.attempted is True
    assert info.value.detail == {"reason": "focus_moved", "prevented": True}
    inserts = [c[1]["text"] for c in conn.calls if c[0] == "Input.insertText"]
    assert len(inserts) == 3 and all(len(t) == browser_mod.FILL_CHUNK_CHARS for t in inserts)
    await asyncio.gather(*conn.tasks)
    assert [c[0] for c in conn.calls[-2:]] == ["Runtime.evaluate", "Runtime.releaseObjectGroup"]
    assert conn.calls[-2][1]["expression"] == browser_mod._EXPR_GUARD_DISARM  # el vigía se desarma
    # Un campo sensible que cambió también detiene y se reporta.
    conn2 = _FakeConn()
    browser._conn = conn2
    _drive_fill(browser, monkeypatch, [dict(ok, sens=True)])
    with pytest.raises(HandsError) as info:
        await browser.fill("w1.1", "abc")
    assert info.value.detail["reason"] == "sensitive_changed" and info.value.attempted is True
    await asyncio.gather(*conn2.tasks)


def _shadow_conn() -> _FakeConn:
    """document.activeElement = anfitrión con shadow root CERRADA → contraseña dentro."""

    def respond(method, params, session_id):
        if method == "Runtime.evaluate":
            return {"result": {"type": "object", "objectId": "HOST"}}
        if method == "DOM.describeNode" and params.get("objectId") == "HOST":
            return {"node": {"nodeType": 1, "nodeName": "X-LOGIN", "backendNodeId": 5, "attributes": [],
                             "shadowRoots": [{"shadowRootType": "closed", "backendNodeId": 7}]}}
        if method == "DOM.resolveNode" and params.get("backendNodeId") == 7:
            return {"object": {"objectId": "ROOT"}}
        if method == "Runtime.callFunctionOn" and params.get("objectId") == "ROOT":
            return {"result": {"type": "object", "objectId": "PW"}}
        if method == "DOM.describeNode" and params.get("objectId") == "PW":
            return {"node": {"nodeType": 1, "nodeName": "INPUT", "backendNodeId": 9,
                             "attributes": ["type", "password"],
                             "shadowRoots": [{"shadowRootType": "user-agent", "backendNodeId": 10}]}}
        return None

    return _FakeConn(respond=respond)


async def test_foco_profundo_atraviesa_shadow_root_cerrada(tmp_path, monkeypatch):
    # Defecto 3: press() sin ref tecleaba en una contraseña dentro de una shadow root cerrada.
    browser = ShokoBrowser(profile_dir=str(tmp_path / "p"))
    conn = _shadow_conn()
    browser._conn = conn
    obj, node = await browser._deep_focus("S1", 3, "g")
    assert obj == "PW" and node["backendNodeId"] == 9
    assert ShokoBrowser._node_sensitivity(node) == ("password", "input", "password")

    async def page(tab_id):
        return "T1", "S1"

    async def main_frame(sid):
        return "F1", "L1", "http://127.0.0.1/"

    async def world(sid, frame_id, loader):
        return 3

    for name, fn in (("_page", page), ("_main_frame", main_frame), ("_world", world)):
        monkeypatch.setattr(browser, name, fn)
    for key in ("Backspace", "Enter", "ArrowLeft"):
        with pytest.raises(HandsError) as info:
            await browser.press(key)
        assert info.value.code == "policy_denied" and info.value.detail["reason"] == "password"
        assert info.value.attempted is False
    assert not [c for c in conn.calls if c[0] == "Input.dispatchKeyEvent"]
    await asyncio.gather(*conn.tasks)


async def test_ventana_emergente_descarta_alertas(tmp_path):
    # Defecto 4: Page solo se habilitaba en la pestaña activa; el alert() de una
    # ventana emergente bloqueaba el proceso compartido.
    browser = ShokoBrowser(profile_dir=str(tmp_path / "p"))
    conn = _FakeConn()
    browser._conn = conn
    popup = {"sessionId": "SP2", "waitingForDebugger": True,
             "targetInfo": {"targetId": "T9", "type": "page", "url": ""}}
    await browser._on_attached(popup, None)
    assert [c[0] for c in conn.calls if c[2] == "SP2"] == [
        "Fetch.enable", "Target.setAutoAttach", "Page.enable", "Page.addScriptToEvaluateOnNewDocument",
        "Runtime.runIfWaitingForDebugger"]
    script = next(c[1] for c in conn.calls if c[0] == "Page.addScriptToEvaluateOnNewDocument")
    assert script["worldName"] == browser_mod._WORLD_NAME and script["runImmediately"] is True
    await browser._on_dialog({"type": "alert", "message": "hola"}, "SP2")
    assert conn.calls[-1] == ("Page.handleJavaScriptDialog", {"accept": False}, "SP2")
    running = {"sessionId": "SP3", "waitingForDebugger": False,
               "targetInfo": {"targetId": "T10", "type": "page", "url": "http://127.0.0.1/"}}
    await browser._on_attached(running, None)
    assert ("Page.handleJavaScriptDialog", {"accept": False}, "SP3") in conn.calls  # un diálogo ya abierto
    await browser._on_oversized({"method": "Page.javascriptDialogOpening", "head": "{}"}, "SP2")
    assert conn.calls[-1] == ("Page.handleJavaScriptDialog", {"accept": False}, "SP2")  # alert gigante


async def test_autoattach_anidado_fallido_deja_la_pagina_pausada(tmp_path):
    # Defecto 8: guarded=True se ponía antes del setAutoAttach anidado.
    browser = ShokoBrowser(profile_dir=str(tmp_path / "p"))
    conn = _FakeConn({"Target.setAutoAttach": [HandsError("timeout", attempted=True)]})
    browser._conn = conn
    page = {"sessionId": "SP", "waitingForDebugger": True,
            "targetInfo": {"targetId": "T1", "type": "page", "url": "about:blank"}}
    await browser._on_attached(page, None)
    session = browser._sessions["SP"]
    assert session.ready.result() is False and not session.guarded
    assert "Runtime.runIfWaitingForDebugger" not in [c[0] for c in conn.calls]
    with pytest.raises(HandsError) as info:
        await browser._ready_session("SP")
    assert info.value.detail["reason"] == "guard_failed"


async def test_close_gana_a_un_ensure_en_curso(tmp_path, monkeypatch):
    # Defecto 5: un close() durante ensure() dejaba un navegador vivo y conectado.
    monkeypatch.setattr(browser_mod, "_require_windows", lambda: None)
    browser = ShokoBrowser(profile_dir=str(tmp_path / "p"))
    started = asyncio.Event()
    cleaned: list = []

    async def slow_ensure(visible):
        started.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cleaned.append("limpio")
            raise
        return PageInfo("T1", "about:blank", "", "L1")

    monkeypatch.setattr(browser, "_ensure_locked", slow_ensure)
    task = asyncio.create_task(browser.ensure(visible=False))
    await started.wait()
    await browser.close()
    assert cleaned == ["limpio"]  # close() esperó a que ensure limpiara lo suyo
    with pytest.raises(HandsError) as info:
        await task
    assert info.value.code == "stopped" and info.value.attempted is False
    # Un ensure que esperaba el candado cuando llegó close() tampoco arranca.
    lock = browser._op_lock()
    await lock.acquire()
    queued = asyncio.create_task(browser.ensure(visible=False))
    await asyncio.sleep(0.01)
    await browser.close()
    lock.release()
    with pytest.raises(HandsError) as info:
        await queued
    assert info.value.code == "stopped"
    # Si ensure termina justo antes de close(), la página no se entrega como viva.
    finished = asyncio.Event()

    async def quick_ensure(visible):
        finished.set()
        await asyncio.sleep(0)
        return PageInfo("T1", "about:blank", "", "L1")

    monkeypatch.setattr(browser, "_ensure_locked", quick_ensure)
    raced = asyncio.create_task(browser.ensure(visible=False))
    await finished.wait()
    await browser.close()
    with pytest.raises(HandsError) as info:
        await raced
    assert info.value.code == "stopped"
    # La cancelación de quien llamó sigue siendo una cancelación.
    started.clear()
    monkeypatch.setattr(browser, "_ensure_locked", slow_ensure)
    own = asyncio.create_task(browser.ensure(visible=False))
    await started.wait()
    own.cancel()
    with pytest.raises(asyncio.CancelledError):
        await own


async def test_cancelar_ensure_durante_la_preparacion_mata_el_navegador(tmp_path, monkeypatch,
                                                                        _sin_procesos_reales):
    # Defecto 8: cancelar en _setup_connection dejaba el navegador vivo y sin guardián.
    monkeypatch.setattr(browser_mod, "_require_windows", lambda: None)
    monkeypatch.setattr(browser_mod, "discover_executable", lambda: "C:/falso/msedge.exe")
    browser = ShokoBrowser(profile_dir=str(tmp_path / "p"))
    proc = _FakeProc()
    conn = _FakeConn()
    in_setup = asyncio.Event()

    async def no_reuse(profile):
        return None

    async def launch(profile, executable):
        browser._proc = proc
        return conn

    async def hanging_setup(c):
        browser._conn = c
        in_setup.set()
        await asyncio.sleep(30)

    for name, fn in (("_try_reuse", no_reuse), ("_launch", launch), ("_setup_connection", hanging_setup)):
        monkeypatch.setattr(browser, name, fn)
    task = asyncio.create_task(browser.ensure(visible=False))
    await in_setup.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert proc.log[0] == "kill" and conn.closed
    assert browser._proc is None and browser._conn is None
    assert browser.guard_failures()[-1]["reason"] == "setup_failed"


async def test_fallos_antes_del_efecto_no_cuentan_como_intentados(tmp_path):
    # Defecto 6: lecturas y revalidación que vencían salían con attempted=True.
    browser = ShokoBrowser(profile_dir=str(tmp_path / "p"))
    timeouts = {m: [HandsError("timeout", attempted=True) for _ in range(20)]
                for m in ("Page.getFrameTree", "Target.getTargets")}
    browser._conn = _FakeConn(timeouts)
    ready = asyncio.get_running_loop().create_future()
    ready.set_result(True)
    browser._sessions["S1"] = browser_mod._Session("S1", "T1", "page", None, ready, guarded=True,
                                                   page_enabled=True)
    browser._pages["T1"] = "S1"
    browser._current = "T1"
    browser._refs["w1.1"] = _fake_resolved().ref
    calls = (lambda: browser.snapshot(), lambda: browser.read_text(), lambda: browser.read_text(ref="w1.1"),
             lambda: browser.screenshot(), lambda: browser.tabs(), lambda: browser.fill("w1.1", "x"),
             lambda: browser.click("w1.1"), lambda: browser.press("Enter"),
             lambda: browser.press("Enter", ref="w1.1"), lambda: browser.select_option("w1.1", "a"),
             lambda: browser.download(dest_dir=str(tmp_path), url="https://example.com/x"),
             lambda: browser.download(dest_dir=str(tmp_path), ref="w1.1"))
    for call in calls:
        with pytest.raises(HandsError) as info:
            await call()
        assert info.value.code == "timeout" and info.value.attempted is False
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(".shoko-descarga-")]


@pytest.mark.parametrize("expected, actual, match", [
    ("http://h/a", "http://h/a", True),
    ("http://h/a#x", "http://h/a", True),
    ("HTTP://H/a", "http://h/a", True),
    ("http://h", "http://h/", True),
    ("http://h/a", "http://h/b", False),
    ("http://h/rapida", "http://h/lenta2", False),
    ("blob:http://h/uuid", "blob:http://h/uuid", True),
    ("", "http://h/a", False),
])
def test_descarga_por_url(expected, actual, match):
    # Defecto 7: download(ref) aceptaba la descarga que la página iniciara primero.
    assert download_url_matches(expected, actual) is match


def test_descarga_por_redireccion_observada():
    chain = {"j1": ("http://h/r1", None), "j2": ("http://h/final", "j1"), "k1": ("http://h/otro", None)}
    assert download_url_matches("http://h/r1", "http://h/final", chain)
    assert not download_url_matches("http://h/otro", "http://h/final", chain)
    assert not download_url_matches("http://h/nada", "http://h/final", chain)
    loop = {"a": ("http://h/x", "b"), "b": ("http://h/y", "a")}
    assert not download_url_matches("http://h/z", "http://h/x", loop)  # un ciclo no cuelga


def test_cabeceras_de_descarga_forzada():
    # Pedido del coordinador: lo que el navegador mostraría (PDF…) se descarga.
    pdf = [{"name": "Content-Type", "value": "application/pdf"}, {"name": "Content-Length", "value": "10"}]
    assert browser_mod.attachment_headers(pdf) == pdf + [{"name": "Content-Disposition", "value": "attachment"}]
    inline = [{"name": "content-disposition", "value": 'inline; filename="a.pdf"'},
              {"name": "Content-Disposition", "value": "inline"}]
    assert browser_mod.attachment_headers(inline) == [
        {"name": "content-disposition", "value": 'attachment; filename="a.pdf"'}]
    assert browser_mod.attachment_headers([{"name": "Content-Disposition", "value": "Attachment; x=1"}]) is None
    assert browser_mod.attachment_headers(None) is None
    assert browser_mod.attachment_headers(["raro"]) is None


async def test_respuesta_pedida_se_vuelve_descarga_y_ninguna_queda_pausada(tmp_path):
    browser = ShokoBrowser(profile_dir=str(tmp_path / "p"))
    conn = _FakeConn()
    browser._conn = conn
    pdf = {"requestId": "j1", "request": {"url": "http://127.0.0.1:9/archivo.pdf", "method": "GET"},
           "responseStatusCode": 200, "responseStatusText": "OK",
           "responseHeaders": [{"name": "Content-Type", "value": "application/pdf"}]}
    await browser._on_request_paused(pdf, "S1")  # fuera de download(): tal cual
    assert conn.calls[-1] == ("Fetch.continueResponse", {"requestId": "j1"}, "S1")
    browser._force_attachment = "http://127.0.0.1:9/archivo.pdf#p=1"
    browser._redirects = {}
    await browser._on_request_paused(pdf, "S1")
    assert conn.calls[-1] == ("Fetch.continueResponse", {
        "requestId": "j1", "responseCode": 200, "responsePhrase": "OK",
        "responseHeaders": [{"name": "Content-Type", "value": "application/pdf"},
                            {"name": "Content-Disposition", "value": "attachment"}]}, "S1")
    for other in (dict(pdf, request={"url": "http://127.0.0.1:9/otra.pdf", "method": "GET"}),
                  dict(pdf, responseStatusCode=302), dict(pdf, responseStatusCode=404),
                  dict(pdf, request={"url": "http://127.0.0.1:9/archivo.pdf", "method": "POST"}),
                  {"requestId": "j1", "request": pdf["request"], "responseErrorReason": "Failed"}):
        await browser._on_request_paused(other, "S1")
        assert conn.calls[-1] == ("Fetch.continueResponse", {"requestId": "j1"}, "S1")
    # La etapa de respuesta nunca bloquea ni se anota como envío.
    assert browser.blocked_submissions() == () and not [c for c in conn.calls if c[0] == "Fetch.failRequest"]
    # Si continueResponse no existe o falla, se continúa igual: jamás queda pausada.
    failing = _FakeConn({"Fetch.continueResponse": [HandsError("internal")]})
    browser._conn = failing
    await browser._on_request_paused(pdf, "S1")
    assert [c[0] for c in failing.calls] == ["Fetch.continueResponse", "Fetch.continueRequest"]


def test_politica_exige_hosts_ascii():
    # Defecto 8 (IDNA): «faß.de» autorizaba fass.de, otro dominio.
    for bad in (("https://faß.de",), ("https://ςx.gr",), ("https://münchen.de",), ("https://ex%61mple.com",),
                ("https://-malo.example",)):
        with pytest.raises(HandsError) as info:
            normalize_submit_policy(bad)
        assert info.value.code == "invalid_args"
    assert normalize_submit_policy(("https://xn--fa-hia.de",)) == frozenset({"https://xn--fa-hia.de"})
    assert normalize_submit_policy(("http://127.0.0.1:8080", "http://[::1]:9000", "https://a_b.example")) == \
        frozenset({"http://127.0.0.1:8080", "http://[::1]:9000", "https://a_b.example"})
    assert submission_allowed("https://faß.de/pagar", "POST", allow_loopback=False,
                              allowed_origins=frozenset({"https://fass.de"})) is False


async def test_surrogate_suelto_es_hands_error_sin_filtrar_el_texto(tmp_path):
    # Defecto 8: un surrogate suelto salía como UnicodeEncodeError con el texto en su repr.
    secret = "texto-secreto-de-max " + json.loads('"\\ud83d"')
    async with FakeWsServer() as server:
        conn, _peer = await _cdp(server)
        with pytest.raises(HandsError) as info:
            await conn.call("Input.insertText", {"text": secret}, timeout_s=1)
        error = info.value
        assert error.code == "invalid_args" and error.detail["reason"] == "encoding"
        assert "secreto" not in repr(error) + str(error) + repr(error.detail)
        assert error.__context__ is None and error.__cause__ is None
        assert conn._pending == {} and not conn.closed
        with pytest.raises(HandsError) as info:
            await conn._ws.send_text(secret)
        assert info.value.__context__ is None
        await conn.close(timeout_s=0.2)
    browser = ShokoBrowser(profile_dir=str(tmp_path / "p"))
    with pytest.raises(HandsError) as info:
        await browser.fill("w1.1", secret)
    assert info.value.code == "invalid_args" and info.value.attempted is False


async def test_cdp_segundo_close_cancelado_propaga_la_cancelacion():
    # Defecto 8: el segundo close() concurrente se tragaba la cancelación.
    async def mute(peer: Peer) -> None:
        await peer.done.wait()

    async with FakeWsServer(mute) as server:
        conn = await CdpConnection.connect(server.url, timeout_s=5)
        first = asyncio.create_task(conn.close(timeout_s=3.0))
        await asyncio.sleep(0.05)
        second = asyncio.create_task(conn.close(timeout_s=3.0))
        await asyncio.sleep(0.05)
        second.cancel()
        with pytest.raises(asyncio.CancelledError):
            await second
        first.cancel()
        with contextlib.suppress(BaseException):
            await first
        conn.abort()


async def test_envio_bloqueado_no_cuenta_como_navegacion(tmp_path, monkeypatch):
    # Defecto 8: un envío bloqueado se reportaba navigated=True a chrome-error://.
    browser = ShokoBrowser(profile_dir=str(tmp_path / "p"))
    pages = [PageInfo("T1", "chrome-error://chromewebdata/", "127.0.0.1", "L2"),
             PageInfo("T1", "http://127.0.0.1/otra", "Otra", "L3")]

    async def page_info(target_id):
        return pages.pop(0)

    monkeypatch.setattr(browser, "_page_info", page_info)
    mark = browser._blocked_seq
    browser._record_blocked("https://externo.example/x", "POST")
    result = await browser._finish("T1", "L1", mark)
    assert result.submission_blocked is True and result.navigated is False
    assert result.blocked_submissions == ({"origin": "https://externo.example", "method": "POST"},)
    result = await browser._finish("T1", "L1", browser._blocked_seq)
    assert result.navigated is True and result.submission_blocked is False


async def test_clic_o_tecla_cortados_se_sueltan(tmp_path):
    # Defecto 8: mousePressed/keyDown sin su pareja si la acción se cancelaba.
    class Hanging(_FakeConn):
        async def call(self, method, params=None, *, session_id=None, timeout_s=None):
            self.calls.append((method, params, session_id))
            if (params or {}).get("type") in ("mousePressed", "rawKeyDown"):
                await asyncio.sleep(30)
            return {}

    browser = ShokoBrowser(profile_dir=str(tmp_path / "p"))
    for action, expected in ((lambda c: browser._mouse_click(c, "S1", 10.0, 20.0), ["mousePressed", "mouseReleased"]),
                             (lambda c: browser._key("S1", "Backspace"), ["rawKeyDown", "keyUp"])):
        conn = Hanging()
        browser._conn = conn
        task = asyncio.create_task(action(conn))
        await _until(lambda: conn.calls)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.gather(*conn.tasks)
        assert [c[1]["type"] for c in conn.calls] == expected


# --- higiene del código ---------------------------------------------------------------------

_SOURCES = [Path(browser_mod.__file__), Path(ws_mod.__file__),
            Path(browser_mod.__file__).with_name("client.py")]


def test_nunca_lee_cookies_almacenamiento_ni_secretos():
    forbidden = ("Network.getCookies", "Network.getAllCookies", "Storage.", "DOMStorage.", "IndexedDB.",
                 "CacheStorage.", "Network.getResponseBody", "Fetch.getResponseBody", "Autofill.",
                 "Network.getRequestPostData", "Fetch.getRequestPostData")
    for source in _SOURCES:
        text = source.read_text(encoding="utf-8")
        for token in forbidden:
            assert f'"{token}' not in text, (source.name, token)


def test_sin_dependencias_prohibidas():
    for source in _SOURCES:
        text = source.read_text(encoding="utf-8")
        for module in ("psutil", "win32api", "win32con", "pywintypes", "PIL", "comtypes", "websockets",
                       "playwright", "requests"):
            assert not re.search(rf"^\s*(import|from)\s+{module}\b", text, re.M), (source.name, module)
        assert "windll" not in text.replace("WinDLL", "")  # ctypes.WinDLL solo dentro de funciones


def test_codigos_de_error_cerrados():
    codes: set[str] = set()
    for source in _SOURCES:
        codes |= set(re.findall(r'HandsError\(\s*"([a-z_]+)"', source.read_text(encoding="utf-8")))
    assert codes and codes <= ERROR_CODES


def test_base64_de_la_clave_de_handshake():
    key = base64.b64encode(os.urandom(16)).decode()
    assert len(base64.b64decode(expected_accept(key))) == 20
