"""Cliente WebSocket mínimo (RFC 6455) sobre flujos de asyncio, solo loopback.

Existe para hablar con el DevTools del navegador propio de Shoko sin
dependencias nuevas. Por diseño es deliberadamente pequeño y cerrado:

- Solo acepta URLs `ws://` cuyo host sea LITERALMENTE `127.0.0.1`, `::1` o
  `localhost`. No hay resolución DNS: `localhost` se conecta a `127.0.0.1`.
  Cualquier otra cosa (incluido `wss://`, credenciales en la URL o variantes
  como `127.1`) es `HandsError("policy_denied")`.
- Valida `Sec-WebSocket-Accept`, exige `Upgrade: websocket` y rechaza
  extensiones y subprotocolos (no se negocia compresión).
- Tramas del cliente enmascaradas con `os.urandom`; tramas del servidor sin
  máscara, sin bits RSV, con longitud mínima y control ≤ 125 bytes.
- Mensajes de texto y binarios con fragmentación (continuaciones), ping → pong
  automático, cierre con apretón de manos y límite de tamaño por mensaje.
- Un mensaje que excede el límite NO se acumula: si hay `skip_limit_bytes`,
  se lee y descarta por trozos (memoria acotada) y `recv()` devuelve un
  `OversizedMessage` con solo los primeros y últimos bytes, sin cerrar la
  conexión (la capa CDP decide qué hacer con él). Por encima de ese tope, o
  sin él, se cierra con 1009 ANTES de leer la carga.
- `before_fail`: aviso síncrono justo ANTES de que este lado cierre por un
  error del servidor (1002/1007/1009), para que el dueño actúe primero (p. ej.
  terminar el navegador propio antes de que suelte su guardián).
- Un solo lector a la vez (`recv`); los envíos se serializan con un candado.

Los errores son `HandsError` con códigos cerrados; nunca incluyen la carga.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import logging
import os
import struct
from dataclasses import dataclass
from typing import Callable, Final
from urllib.parse import urlsplit

from asuna.hands.models import HandsError

logger = logging.getLogger(__name__)

_GUID: Final = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
LOOPBACK_HOSTS: Final[frozenset[str]] = frozenset({"127.0.0.1", "::1", "localhost"})
DEFAULT_MAX_MESSAGE_BYTES: Final = 32 * 1024 * 1024
MAX_SKIP_LIMIT_BYTES: Final = 1 << 40
HEAD_KEEP_BYTES: Final = 16 * 1024
TAIL_KEEP_BYTES: Final = 1024
_READ_CHUNK_BYTES: Final = 1024 * 1024
_MAX_URL_CHARS: Final = 2048
_MAX_HANDSHAKE_BYTES: Final = 16 * 1024

OP_CONT: Final = 0x0
OP_TEXT: Final = 0x1
OP_BINARY: Final = 0x2
OP_CLOSE: Final = 0x8
OP_PING: Final = 0x9
OP_PONG: Final = 0xA
_DATA_OPS: Final = frozenset({OP_CONT, OP_TEXT, OP_BINARY})
_CONTROL_OPS: Final = frozenset({OP_CLOSE, OP_PING, OP_PONG})

# Códigos de cierre (RFC 6455 §7.4.1).
CLOSE_NORMAL: Final = 1000
CLOSE_PROTOCOL_ERROR: Final = 1002
CLOSE_NO_STATUS: Final = 1005
CLOSE_ABNORMAL: Final = 1006
CLOSE_INVALID_DATA: Final = 1007
CLOSE_TOO_BIG: Final = 1009


class WebSocketClosed(HandsError):
    """La conexión WebSocket terminó (cierre limpio, error de protocolo o
    caída). `reason` es un código cerrado, nunca texto del servidor."""

    def __init__(self, close_code: int | None, reason: str = "closed") -> None:
        super().__init__(
            "browser_unavailable",
            "conexión WebSocket cerrada",
            detail={"close_code": close_code, "reason": reason},
        )
        self.close_code = close_code
        self.reason = reason


@dataclass(frozen=True, repr=False)
class OversizedMessage:
    """Mensaje que superó el límite y se descartó SIN acumularlo.

    Solo conserva los primeros `HEAD_KEEP_BYTES` y los últimos
    `TAIL_KEEP_BYTES` (bastan para identificar un mensaje CDP: `id`, método,
    `sessionId`). Puede contener texto de la página: nunca se registra.
    """

    opcode: int
    size: int
    head: bytes
    tail: bytes

    def __repr__(self) -> str:
        return f"OversizedMessage(size={self.size})"


def parse_loopback_url(url: str) -> tuple[str, str, int, str]:
    """Valida una URL `ws://` de loopback literal.

    Devuelve `(host_de_conexión, cabecera_host, puerto, recurso)`. Nunca
    resuelve nombres: `localhost` se traduce a `127.0.0.1` sin DNS.
    """
    if not isinstance(url, str) or not url or len(url) > _MAX_URL_CHARS:
        raise HandsError("invalid_args", "URL WebSocket inválida")
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in url):
        raise HandsError("invalid_args", "URL WebSocket con caracteres de control")
    try:
        parts = urlsplit(url)
    except ValueError:
        raise HandsError("invalid_args", "URL WebSocket inválida") from None
    if parts.scheme.lower() != "ws":
        raise HandsError("policy_denied", "solo se permite ws:// en loopback")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise HandsError("policy_denied", "la URL WebSocket no admite credenciales")
    host = (parts.hostname or "").lower()
    if host not in LOOPBACK_HOSTS:
        raise HandsError("policy_denied", "solo se permite loopback literal")
    try:
        port = parts.port
    except ValueError:
        raise HandsError("invalid_args", "puerto WebSocket inválido") from None
    if port is None:
        port = 80
    if not 1 <= port <= 65535:
        raise HandsError("invalid_args", "puerto WebSocket inválido")
    if parts.fragment:
        raise HandsError("invalid_args", "una URL WebSocket no lleva fragmento")
    resource = parts.path or "/"
    if parts.query:
        resource = f"{resource}?{parts.query}"
    connect_host = "127.0.0.1" if host == "localhost" else host
    host_header = f"[{host}]" if ":" in host else host
    if parts.port is not None:
        host_header = f"{host_header}:{port}"
    return connect_host, host_header, port, resource


def expected_accept(key: str) -> str:
    """Valor esperado de `Sec-WebSocket-Accept` para una clave dada."""
    digest = hashlib.sha1((key + _GUID).encode("ascii")).digest()
    return base64.b64encode(digest).decode("ascii")


def mask_payload(payload: bytes, key: bytes) -> bytes:
    """XOR de la carga con la máscara de 4 bytes (rápido para cargas grandes)."""
    n = len(payload)
    if n == 0:
        return b""
    repeated = (key * (n // 4 + 1))[:n]
    return (int.from_bytes(payload, "little") ^ int.from_bytes(repeated, "little")).to_bytes(n, "little")


def _encode_frame(opcode: int, payload: bytes, *, fin: bool = True) -> bytes:
    """Trama de cliente: siempre enmascarada."""
    first = (0x80 if fin else 0x00) | opcode
    n = len(payload)
    if n < 126:
        header = struct.pack("!BB", first, 0x80 | n)
    elif n < 65536:
        header = struct.pack("!BBH", first, 0x80 | 126, n)
    else:
        header = struct.pack("!BBQ", first, 0x80 | 127, n)
    key = os.urandom(4)
    return header + key + mask_payload(payload, key)


async def connect(url: str, *, timeout_s: float = 10.0,
                  max_message_bytes: int = DEFAULT_MAX_MESSAGE_BYTES,
                  skip_limit_bytes: int = 0) -> "WebSocket":
    """Abre una conexión WebSocket de loopback y completa el apretón de manos.

    `skip_limit_bytes` > `max_message_bytes` activa el descarte acotado de
    mensajes grandes (ver `OversizedMessage`); 0 = todo exceso cierra con 1009.
    """
    connect_host, host_header, port, resource = parse_loopback_url(url)
    if not (isinstance(timeout_s, (int, float)) and 0 < timeout_s <= 300):
        raise HandsError("invalid_args", "plazo de conexión inválido")
    if not (isinstance(max_message_bytes, int) and 1 <= max_message_bytes <= 1 << 31):
        raise HandsError("invalid_args", "límite de mensaje inválido")
    if not (isinstance(skip_limit_bytes, int) and 0 <= skip_limit_bytes <= MAX_SKIP_LIMIT_BYTES):
        raise HandsError("invalid_args", "tope de descarte inválido")
    writer: asyncio.StreamWriter | None = None
    try:
        async with asyncio.timeout(timeout_s):
            try:
                reader, writer = await asyncio.open_connection(connect_host, port)
            except OSError:
                raise HandsError("browser_unavailable", "no se pudo conectar al WebSocket",
                                 detail={"reason": "connect"}) from None
            key = base64.b64encode(os.urandom(16)).decode("ascii")
            request = (
                f"GET {resource} HTTP/1.1\r\n"
                f"Host: {host_header}\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\n"
                "Sec-WebSocket-Version: 13\r\n"
                "\r\n"
            )
            writer.write(request.encode("ascii"))
            await writer.drain()
            try:
                head = await reader.readuntil(b"\r\n\r\n")
            except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionError):
                raise HandsError("browser_unavailable", "apretón de manos WebSocket incompleto",
                                 detail={"reason": "handshake"}) from None
            if len(head) > _MAX_HANDSHAKE_BYTES:
                raise HandsError("browser_unavailable", "cabeceras WebSocket demasiado grandes",
                                 detail={"reason": "handshake"})
            _check_handshake(head, key)
    except TimeoutError:
        if writer is not None:
            writer.transport.abort()
        raise HandsError("timeout", "el WebSocket no respondió a tiempo") from None
    except BaseException:
        if writer is not None:
            writer.transport.abort()
        raise
    return WebSocket(reader, writer, max_message_bytes=max_message_bytes, skip_limit_bytes=skip_limit_bytes)


def _check_handshake(head: bytes, key: str) -> None:
    try:
        text = head.decode("latin-1")
    except UnicodeDecodeError:  # pragma: no cover - latin-1 nunca falla
        raise HandsError("browser_unavailable", detail={"reason": "handshake"}) from None
    lines = text.split("\r\n")
    status = lines[0].split(" ", 2)
    if len(status) < 2 or not status[0].startswith("HTTP/1.1") or status[1] != "101":
        code = int(status[1]) if len(status) >= 2 and status[1].isdigit() else None
        raise HandsError("browser_unavailable", "el servidor no aceptó el WebSocket",
                         detail={"reason": "handshake_status", "status": code})
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if not line:
            continue
        name, sep, value = line.partition(":")
        if not sep:
            raise HandsError("browser_unavailable", detail={"reason": "handshake_header"})
        name = name.strip().lower()
        value = value.strip()
        headers[name] = f"{headers[name]}, {value}" if name in headers else value
    if headers.get("upgrade", "").lower() != "websocket":
        raise HandsError("browser_unavailable", detail={"reason": "handshake_upgrade"})
    tokens = [t.strip().lower() for t in headers.get("connection", "").split(",")]
    if "upgrade" not in tokens:
        raise HandsError("browser_unavailable", detail={"reason": "handshake_connection"})
    if headers.get("sec-websocket-accept", "") != expected_accept(key):
        raise HandsError("browser_unavailable", "Sec-WebSocket-Accept no coincide",
                         detail={"reason": "handshake_accept"})
    if "sec-websocket-extensions" in headers:
        raise HandsError("browser_unavailable", "extensiones WebSocket no pedidas",
                         detail={"reason": "handshake_extensions"})
    if "sec-websocket-protocol" in headers:
        raise HandsError("browser_unavailable", "subprotocolo WebSocket no pedido",
                         detail={"reason": "handshake_protocol"})


class WebSocket:
    """Conexión abierta. Usar `connect()` para crearla."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, *,
                 max_message_bytes: int = DEFAULT_MAX_MESSAGE_BYTES, skip_limit_bytes: int = 0) -> None:
        self._reader = reader
        self._writer = writer
        self._max = max_message_bytes
        self._skip_limit = skip_limit_bytes if skip_limit_bytes > max_message_bytes else 0
        self._send_lock = asyncio.Lock()
        self._closed = False
        self._close_sent = False
        self._close_received = asyncio.Event()
        self._recv_active = False
        self.close_code: int | None = None
        # Aviso síncrono ANTES de que este lado cierre por culpa del servidor;
        # recibe el motivo cerrado (p. ej. "message_too_big").
        self.before_fail: Callable[[str], None] | None = None

    def __repr__(self) -> str:
        return f"WebSocket(closed={self._closed})"

    @property
    def closed(self) -> bool:
        return self._closed

    # --- envío -----------------------------------------------------------

    async def send_text(self, text: str) -> None:
        try:
            data: bytes | None = text.encode("utf-8")
        except UnicodeEncodeError:
            # p. ej. un surrogate suelto. Se lanza FUERA del except: la
            # excepción original (que cita el texto) no queda encadenada.
            data = None
        if data is None:
            raise HandsError("invalid_args", "texto no representable en UTF-8", detail={"reason": "encoding"})
        if len(data) > self._max:
            raise HandsError("invalid_args", "mensaje WebSocket demasiado grande")
        await self._send_frame(OP_TEXT, data)

    async def send_binary(self, data: bytes) -> None:
        if len(data) > self._max:
            raise HandsError("invalid_args", "mensaje WebSocket demasiado grande")
        await self._send_frame(OP_BINARY, bytes(data))

    async def ping(self, payload: bytes = b"") -> None:
        if len(payload) > 125:
            raise HandsError("invalid_args", "ping demasiado grande")
        await self._send_frame(OP_PING, payload)

    async def _send_frame(self, opcode: int, payload: bytes) -> None:
        if self._closed or (self._close_sent and opcode != OP_CLOSE):
            raise WebSocketClosed(self.close_code, "closed")
        frame = _encode_frame(opcode, payload)
        async with self._send_lock:
            if self._closed:
                raise WebSocketClosed(self.close_code, "closed")
            try:
                self._writer.write(frame)
                await self._writer.drain()
            except (ConnectionError, OSError, RuntimeError):
                self._abort(CLOSE_ABNORMAL)
                raise WebSocketClosed(CLOSE_ABNORMAL, "abnormal") from None

    # --- recepción -------------------------------------------------------

    async def recv(self) -> str | bytes | OversizedMessage:
        """Siguiente mensaje completo (`str` para texto, `bytes` para binario,
        `OversizedMessage` si excedió el límite y se descartó).

        Atiende ping/pong y el cierre. Al cerrarse la conexión lanza
        `WebSocketClosed`. Solo puede haber un `recv` a la vez.
        """
        if self._closed:
            raise WebSocketClosed(self.close_code, "closed")
        if self._recv_active:
            raise HandsError("internal", "recv concurrente en el mismo WebSocket")
        self._recv_active = True
        try:
            return await self._recv_message()
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            self._abort(CLOSE_ABNORMAL)
            raise WebSocketClosed(CLOSE_ABNORMAL, "abnormal") from None
        finally:
            self._recv_active = False

    async def _recv_message(self) -> str | bytes | OversizedMessage:
        fragments: list[bytes] = []
        total = 0
        message_op: int | None = None
        skipping = False
        head = b""
        tail = bytearray()
        while True:
            fin, opcode, length = await self._read_header()
            if opcode in _CONTROL_OPS:
                payload = await self._reader.readexactly(length) if length else b""
                if opcode == OP_PING:
                    with contextlib.suppress(WebSocketClosed):
                        if not self._close_sent:
                            await self._send_frame(OP_PONG, payload)
                    continue
                if opcode == OP_PONG:
                    continue
                await self._on_close_frame(payload)
                raise WebSocketClosed(self.close_code, "closed")
            if opcode == OP_CONT:
                if message_op is None:
                    await self._fail(CLOSE_PROTOCOL_ERROR, "protocol_error")
            else:
                if message_op is not None:
                    await self._fail(CLOSE_PROTOCOL_ERROR, "protocol_error")
                message_op = opcode
            if total + length > (self._skip_limit if skipping else self._max):
                if total + length > self._skip_limit:
                    # Se corta ANTES de leer la carga: nunca se acumula de más.
                    await self._fail(CLOSE_TOO_BIG, "message_too_big")
                # Excede el límite pero cabe en el tope de descarte: se lee por
                # trozos sin acumular y se entrega solo su cabeza y su cola.
                skipping = True
                joined = b"".join(fragments)
                fragments = []
                head = joined[:HEAD_KEEP_BYTES]
                tail = bytearray(joined[-TAIL_KEEP_BYTES:])
            if skipping:
                head = await self._skim(length, head, tail)
            else:
                fragments.append(await self._reader.readexactly(length) if length else b"")
            total += length
            if fin:
                if skipping:
                    return OversizedMessage(int(message_op or 0), total, bytes(head), bytes(tail))
                data = b"".join(fragments)
                if message_op == OP_TEXT:
                    try:
                        return data.decode("utf-8")
                    except UnicodeDecodeError:
                        await self._fail(CLOSE_INVALID_DATA, "invalid_utf8")
                return data

    async def _read_header(self) -> tuple[bool, int, int]:
        """Cabecera de una trama del servidor ya validada: (fin, opcode, longitud)."""
        b1, b2 = await self._reader.readexactly(2)
        fin = bool(b1 & 0x80)
        rsv = b1 & 0x70
        opcode = b1 & 0x0F
        masked = bool(b2 & 0x80)
        length = b2 & 0x7F
        if rsv or masked or (opcode not in _DATA_OPS and opcode not in _CONTROL_OPS):
            await self._fail(CLOSE_PROTOCOL_ERROR, "protocol_error")
        if length == 126:
            (length,) = struct.unpack("!H", await self._reader.readexactly(2))
            if length < 126:
                await self._fail(CLOSE_PROTOCOL_ERROR, "protocol_error")
        elif length == 127:
            (length,) = struct.unpack("!Q", await self._reader.readexactly(8))
            if length >> 63 or length < 65536:
                await self._fail(CLOSE_PROTOCOL_ERROR, "protocol_error")
        if opcode in _CONTROL_OPS and (not fin or length > 125):
            await self._fail(CLOSE_PROTOCOL_ERROR, "protocol_error")
        return fin, opcode, length

    async def _skim(self, length: int, head: bytes, tail: bytearray) -> bytes:
        """Lee y descarta `length` bytes por trozos; conserva la cabeza y la cola."""
        remaining = length
        while remaining:
            chunk = await self._reader.readexactly(min(remaining, _READ_CHUNK_BYTES))
            remaining -= len(chunk)
            if len(head) < HEAD_KEEP_BYTES:
                head += chunk[:HEAD_KEEP_BYTES - len(head)]
            tail += chunk[-TAIL_KEEP_BYTES:]
            if len(tail) > TAIL_KEEP_BYTES:
                del tail[:-TAIL_KEEP_BYTES]
        return head

    async def _on_close_frame(self, payload: bytes) -> None:
        code = CLOSE_NO_STATUS
        if len(payload) == 1:
            code = CLOSE_PROTOCOL_ERROR
        elif len(payload) >= 2:
            (code,) = struct.unpack("!H", payload[:2])
        self.close_code = code
        self._close_received.set()
        if not self._close_sent:
            echo = CLOSE_NORMAL if code in (CLOSE_NO_STATUS, CLOSE_ABNORMAL) else code
            with contextlib.suppress(WebSocketClosed):
                self._close_sent = True
                await self._send_frame(OP_CLOSE, struct.pack("!H", echo))
        self._abort(code)

    async def _fail(self, code: int, reason: str) -> None:
        """Error de protocolo del servidor: se cierra con `code` y se lanza.

        Si el cierre lo decide este lado (no estaba cerrando ya), primero se
        avisa a `before_fail` de forma síncrona."""
        if not self._close_sent and not self._closed:
            hook = self.before_fail
            if hook is not None:
                try:
                    hook(reason)
                except Exception as exc:  # noqa: BLE001 - el aviso nunca impide cerrar
                    logger.debug("websocket: before_fail falló con %s", type(exc).__name__)
            self._close_sent = True
            with contextlib.suppress(WebSocketClosed, asyncio.TimeoutError):
                async with asyncio.timeout(1.0):
                    await self._send_frame(OP_CLOSE, struct.pack("!H", code))
        self._abort(code)
        raise WebSocketClosed(code, reason)

    # --- cierre ----------------------------------------------------------

    async def close(self, code: int = CLOSE_NORMAL, *, timeout_s: float = 2.0) -> None:
        """Cierre limpio: envía la trama de cierre y espera la del servidor
        (acotado). Si otro `recv` está activo, él recibe la respuesta."""
        if self._closed:
            return
        try:
            if not self._close_sent:
                self._close_sent = True
                with contextlib.suppress(WebSocketClosed):
                    await self._send_frame(OP_CLOSE, struct.pack("!H", code))
            async with asyncio.timeout(timeout_s):
                if self._recv_active:
                    await self._close_received.wait()
                else:
                    await self._drain_until_close()
        except (TimeoutError, WebSocketClosed, asyncio.IncompleteReadError, ConnectionError, OSError):
            pass
        except asyncio.CancelledError:
            self._abort(CLOSE_ABNORMAL)
            raise
        finally:
            if not self._closed:
                self._abort(self.close_code if self.close_code is not None else code)

    async def _drain_until_close(self) -> None:
        self._recv_active = True
        try:
            while not self._closed:
                _fin, opcode, length = await self._read_header()
                if opcode == OP_CLOSE:
                    payload = await self._reader.readexactly(length) if length else b""
                    await self._on_close_frame(payload)
                    return
                await self._skim(length, b"", bytearray())  # se descarta sin acumular
        finally:
            self._recv_active = False

    def abort(self) -> None:
        """Corta la conexión sin apretón de manos."""
        self._abort(CLOSE_ABNORMAL)

    def _abort(self, code: int | None) -> None:
        if self._closed:
            return
        self._closed = True
        if self.close_code is None:
            self.close_code = code
        self._close_received.set()
        with contextlib.suppress(Exception):
            self._writer.transport.abort()
