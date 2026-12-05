"""Conexión Chrome DevTools Protocol sobre el WebSocket mínimo de loopback.

- `call()` empareja respuestas por `id`, con plazo obligatorio por llamada y
  sesiones planas (`sessionId` en el mensaje, `Target.attachToTarget` con
  `flatten=True`).
- Los errores de CDP se traducen a `HandsError`: `target_gone` cuando el nodo,
  el contexto, la sesión o el objetivo ya no existen; `internal` en cualquier
  otro caso. El detalle lleva el método, el código numérico de CDP y una
  clase cerrada (`cdp_kind`), NUNCA el mensaje de CDP (puede citar la página).
- Eventos: `on(nombre, callback)` devuelve la función para desuscribirse;
  `stream()` abre un búfer acotado que se registra ANTES de provocar el efecto
  (así no se pierde un evento rápido) y `wait_for()` es el atajo de un solo uso.
- Un único lector por conexión; `close()` falla todas las llamadas pendientes
  y despierta a quien espere eventos.
- Mensajes demasiado grandes (ver `websocket.OversizedMessage`): no tiran la
  conexión. Una respuesta enorme falla SOLO su llamada (`message_too_big`); un
  evento enorme se entrega como `OVERSIZED_EVENT` con el método, la sesión y
  la cabeza del mensaje (dato no confiable, jamás se registra).
- `on_lost()`: aviso síncrono cuando la conexión se pierde SIN que este lado
  la haya cerrado (caída, cierre del navegador o error de protocolo). Si el
  corte lo decide este lado, el aviso llega ANTES de enviar el cierre.

Nada de este módulo registra contenido: solo tipos de excepción y códigos.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import inspect
import itertools
import json
import logging
import re
from dataclasses import dataclass
from typing import Any, Callable, Final, Iterable

from asuna.hands.cdp import websocket
from asuna.hands.cdp.websocket import OversizedMessage, WebSocket, WebSocketClosed
from asuna.hands.models import HandsError
from asuna.hands.deadline import WorkDeadline

logger = logging.getLogger(__name__)

DEFAULT_CALL_TIMEOUT_S = 15.0
_MAX_CALL_TIMEOUT_S = 600.0

# Evento sintético de este módulo (el dominio en minúsculas no existe en CDP).
OVERSIZED_EVENT: Final = "manos.oversized"
_BIG_ID: Final = re.compile(rb'^\s*\{\s*"id"\s*:\s*(\d{1,18})\s*[,}]')
_BIG_METHOD: Final = re.compile(rb'^\s*\{\s*"method"\s*:\s*"([A-Za-z]{1,64}\.[A-Za-z]{1,64})"')
_BIG_SESSION: Final = re.compile(rb'"sessionId"\s*:\s*"([0-9A-Za-z._-]{1,128})"\s*\}\s*$')


class _AnySession:
    def __repr__(self) -> str:
        return "ANY_SESSION"


ANY_SESSION: Any = _AnySession()

EventCallback = Callable[[dict[str, Any], "str | None"], Any]

# Mensajes de CDP que significan «ese nodo/contexto/objetivo ya no existe».
# Se comparan en minúsculas y nunca se copian al error.
_GONE_MARKERS: tuple[str, ...] = (
    "no node with given id",
    "could not find node with given id",
    "no node found for given backend id",
    "node with given id does not belong to the document",
    "node is detached from document",
    "no target with given id",
    "session with given id not found",
    "no session with given id",
    "target closed",
    "cannot find context with specified id",
    "could not find object with given id",
    "execution context was destroyed",
    "no frame with given id",
    "frame with the given id was not found",
    "inspected target navigated or closed",
)
_NO_LAYOUT_MARKERS: tuple[str, ...] = (
    "could not compute content quads",
    "could not compute box model",
    "node does not have a layout object",
    "no layout object",
)


def classify_cdp_error(error: Any) -> str:
    """Clase cerrada de un error de CDP: gone | no_layout | invalid_params |
    method_not_found | other."""
    if not isinstance(error, dict):
        return "other"
    message = str(error.get("message", "")).lower()
    code = error.get("code")
    if any(marker in message for marker in _GONE_MARKERS):
        return "gone"
    if any(marker in message for marker in _NO_LAYOUT_MARKERS):
        return "no_layout"
    if code == -32601:
        return "method_not_found"
    if code == -32602:
        return "invalid_params"
    return "other"


def cdp_error(method: str, error: Any) -> HandsError:
    """Traduce el error de una respuesta CDP a `HandsError` sin contenido."""
    kind = classify_cdp_error(error)
    code = error.get("code") if isinstance(error, dict) else None
    detail = {"method": method, "cdp_code": code if isinstance(code, int) else None, "cdp_kind": kind}
    if kind == "gone":
        return HandsError("target_gone", "el objetivo del navegador ya no existe", detail=detail)
    return HandsError("internal", "CDP devolvió un error", detail=detail)


@dataclass(frozen=True, repr=False)
class CdpEvent:
    name: str
    params: dict[str, Any]
    session_id: str | None

    def __repr__(self) -> str:
        return f"CdpEvent({self.name!r})"


class EventStream:
    """Búfer acotado de eventos CDP de uno o varios nombres.

    Se abre ANTES de provocar el efecto y se cierra al terminar (también es
    gestor de contexto). Si la conexión se cierra, `next()` falla con
    `browser_unavailable` en vez de esperar al plazo.
    """

    def __init__(self, conn: "CdpConnection", names: tuple[str, ...], session_id: Any,
                 max_buffer: int) -> None:
        self._conn = conn
        self.names = names
        self._session_id = session_id
        self._buffer: collections.deque[CdpEvent] = collections.deque(maxlen=max_buffer)
        self._signal = asyncio.Event()
        self._closed = False
        self.overflowed = False
        self._unsubscribes = [conn._add_listener(name, self._push, session_id) for name in names]

    def __repr__(self) -> str:
        return f"EventStream({','.join(self.names)})"

    def __enter__(self) -> "EventStream":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _push(self, params: dict[str, Any], session_id: str | None, name: str) -> None:
        if self._closed:
            return
        if len(self._buffer) == self._buffer.maxlen:
            self.overflowed = True
        self._buffer.append(CdpEvent(name, params, session_id))
        self._signal.set()

    def _wake(self) -> None:
        self._signal.set()

    def pending(self) -> tuple[CdpEvent, ...]:
        return tuple(self._buffer)

    async def next(self, *, timeout_s: float) -> CdpEvent:
        """Siguiente evento del búfer; `HandsError("timeout")` al vencer."""
        try:
            async with asyncio.timeout(max(0.0, timeout_s)):
                while True:
                    if self._buffer:
                        return self._buffer.popleft()
                    if self._conn.closed or self._closed:
                        raise HandsError("browser_unavailable", "conexión CDP cerrada",
                                         detail={"reason": "disconnected"})
                    self._signal.clear()
                    await self._signal.wait()
        except TimeoutError:
            raise HandsError("timeout", "evento CDP no recibido a tiempo",
                             detail={"event": ",".join(self.names)}) from None

    async def wait(self, predicate: Callable[[dict[str, Any]], bool] | None = None, *,
                   timeout_s: float) -> dict[str, Any]:
        """Primer evento que cumple `predicate` (descarta los anteriores)."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, timeout_s)
        while True:
            event = await self.next(timeout_s=deadline - loop.time())
            if predicate is None or predicate(event.params):
                return event.params

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for unsubscribe in self._unsubscribes:
            unsubscribe()
        self._unsubscribes = []
        self._conn._streams.discard(self)
        self._signal.set()


@dataclass
class _Listener:
    callback: Callable[..., Any]
    session_id: Any
    with_name: bool


class CdpConnection:
    """Conexión CDP de un solo lector. Crear con `CdpConnection.connect()` o
    envolviendo un `WebSocket` ya abierto (dentro de un bucle en marcha)."""

    def __init__(self, ws: WebSocket, *, default_timeout_s: float = DEFAULT_CALL_TIMEOUT_S) -> None:
        self._ws = ws
        self._default_timeout = default_timeout_s
        self._ids = itertools.count(1)
        self._pending: dict[int, tuple[asyncio.Future[dict[str, Any]], str]] = {}
        self._modal_sessions: set[str] = set()
        self._deadlines: dict[int, tuple[str | None, WorkDeadline]] = {}
        self._listeners: dict[str, list[_Listener]] = {}
        self._streams: set[EventStream] = set()
        self._tasks: set[asyncio.Task[Any]] = set()
        self._close_callbacks: list[Callable[[], None]] = []
        self._lost_callbacks: list[Callable[[str], None]] = []
        self._lost_reason: str | None = None
        self._closed = False
        self._closing = False
        with contextlib.suppress(AttributeError):
            ws.before_fail = self._lost
        self._reader = asyncio.get_running_loop().create_task(self._read_loop())

    def __repr__(self) -> str:
        return f"CdpConnection(closed={self._closed}, pending={len(self._pending)})"

    @classmethod
    async def connect(cls, url: str, *, timeout_s: float = 10.0,
                      max_message_bytes: int = websocket.DEFAULT_MAX_MESSAGE_BYTES,
                      skip_limit_bytes: int = 0,
                      default_timeout_s: float = DEFAULT_CALL_TIMEOUT_S) -> "CdpConnection":
        ws = await websocket.connect(url, timeout_s=timeout_s, max_message_bytes=max_message_bytes,
                                     skip_limit_bytes=skip_limit_bytes)
        return cls(ws, default_timeout_s=default_timeout_s)

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def lost_reason(self) -> str | None:
        """Código cerrado si la conexión se perdió sin que este lado la cerrara."""
        return self._lost_reason

    def on_close(self, callback: Callable[[], None]) -> None:
        """Callback síncrono al cerrarse la conexión (una vez)."""
        if self._closed:
            with contextlib.suppress(Exception):
                callback()
            return
        self._close_callbacks.append(callback)

    def on_lost(self, callback: Callable[[str], None]) -> None:
        """Callback síncrono `callback(motivo)` si la conexión se pierde sin que
        este lado la cierre (una vez). No se llama tras `close()`/`abort()`."""
        if self._lost_reason is not None:
            with contextlib.suppress(Exception):
                callback(self._lost_reason)
            return
        self._lost_callbacks.append(callback)

    def _lost(self, reason: str) -> None:
        if self._closing or self._lost_reason is not None:
            return
        self._lost_reason = reason if isinstance(reason, str) and reason.isidentifier() else "disconnected"
        callbacks, self._lost_callbacks = self._lost_callbacks, []
        for callback in callbacks:
            try:
                callback(self._lost_reason)
            except Exception as exc:  # noqa: BLE001
                logger.debug("cdp: callback de pérdida falló con %s", type(exc).__name__)

    # --- llamadas --------------------------------------------------------

    def modal_wait(self, session_id: str, waiting: bool) -> None:
        """Pause only page commands blocked by a native JavaScript dialog.

        Network guards and the command answering the dialog stay bounded.
        """
        if waiting:
            self._modal_sessions.add(session_id)
        else:
            self._modal_sessions.discard(session_id)
        for sid, deadline in tuple(self._deadlines.values()):
            if sid == session_id:
                deadline.pause() if waiting else deadline.resume()

    async def call(self, method: str, params: dict[str, Any] | None = None, *,
                   session_id: str | None = None, timeout_s: float | None = None) -> dict[str, Any]:
        """Envía un comando y espera su respuesta emparejada por `id`.

        Al vencer el plazo: `HandsError("timeout", attempted=True)` (el comando
        ya salió; su efecto pudo ocurrir). Cancelación segura: la respuesta
        tardía se descarta.
        """
        if not isinstance(method, str) or not method or len(method) > 128:
            raise HandsError("invalid_args", "método CDP inválido")
        timeout = self._default_timeout if timeout_s is None else timeout_s
        if not (isinstance(timeout, (int, float)) and 0 < timeout <= _MAX_CALL_TIMEOUT_S):
            raise HandsError("invalid_args", "plazo CDP inválido")
        if self._closed or self._closing:
            raise HandsError("browser_unavailable", "conexión CDP cerrada",
                             detail={"method": method, "reason": "disconnected"})
        msg_id = next(self._ids)
        message: dict[str, Any] = {"id": msg_id, "method": method, "params": params or {}}
        if session_id is not None:
            message["sessionId"] = session_id
        data: str | None
        try:
            data = json.dumps(message, ensure_ascii=False, separators=(",", ":"))
            data.encode("utf-8")  # un surrogate suelto falla aquí, no a medio envío
        except (TypeError, ValueError):
            # UnicodeEncodeError es ValueError. Se lanza FUERA del except para
            # que la excepción original (cuyo repr cita el texto) no quede
            # encadenada al error.
            data = None
        if data is None:
            raise HandsError("invalid_args", "parámetros CDP no serializables",
                             detail={"method": method, "reason": "encoding"})
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[msg_id] = (future, method)
        sent = False
        try:
            try:
                await self._ws.send_text(data)
            except WebSocketClosed:
                raise HandsError("browser_unavailable", "conexión CDP cerrada",
                                 detail={"method": method, "reason": "disconnected"}) from None
            sent = True
            modal_blocked = method.startswith(("Input.", "Runtime.", "DOM.")) or method in (
                "Page.navigate", "Page.navigateToHistoryEntry", "Page.getFrameTree", "Page.captureScreenshot")
            deadline = WorkDeadline(timeout, paused=modal_blocked and session_id in self._modal_sessions)
            async with deadline:
                if modal_blocked:
                    self._deadlines[msg_id] = (session_id, deadline)
                return await future
        except TimeoutError:
            raise HandsError("timeout", "CDP no respondió a tiempo", attempted=sent,
                             detail={"method": method}) from None
        finally:
            self._pending.pop(msg_id, None)
            self._deadlines.pop(msg_id, None)
            if not future.done():
                future.cancel()

    # --- eventos ---------------------------------------------------------

    def on(self, name: str, callback: EventCallback, *, session_id: Any = ANY_SESSION) -> Callable[[], None]:
        """Suscribe `callback(params, session_id)` al evento `name`.

        Se llama en el lector, en orden. Si devuelve un awaitable, se agenda
        como tarea propia (se cancela en `close()`). Sus excepciones se
        registran solo por tipo. Devuelve la función que desuscribe.
        """
        return self._add_listener(name, callback, session_id, with_name=False)

    def stream(self, names: str | Iterable[str], *, session_id: Any = ANY_SESSION,
               max_buffer: int = 1000) -> EventStream:
        names_tuple = (names,) if isinstance(names, str) else tuple(names)
        if not names_tuple:
            raise HandsError("invalid_args", "stream sin eventos")
        stream = EventStream(self, names_tuple, session_id, max_buffer)
        self._streams.add(stream)
        return stream

    async def wait_for(self, name: str, predicate: Callable[[dict[str, Any]], bool] | None = None, *,
                       timeout_s: float, session_id: Any = ANY_SESSION) -> dict[str, Any]:
        """Espera el primer `name` que cumpla `predicate` a partir de AHORA."""
        with self.stream(name, session_id=session_id) as stream:
            return await stream.wait(predicate, timeout_s=timeout_s)

    def _add_listener(self, name: str, callback: Callable[..., Any], session_id: Any,
                      with_name: bool = True) -> Callable[[], None]:
        listener = _Listener(callback, session_id, with_name)
        self._listeners.setdefault(name, []).append(listener)

        def unsubscribe() -> None:
            listeners = self._listeners.get(name)
            if listeners and listener in listeners:
                listeners.remove(listener)
                if not listeners:
                    self._listeners.pop(name, None)

        return unsubscribe

    def spawn(self, coro: Any) -> asyncio.Task[Any]:
        """Agenda una tarea propia de la conexión (cancelada en `close()`)."""
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._task_done)
        return task

    def _task_done(self, task: asyncio.Task[Any]) -> None:
        self._tasks.discard(task)
        if not task.cancelled():
            exc = task.exception()
            if exc is not None:
                logger.debug("cdp: tarea de evento terminó con %s", type(exc).__name__)

    # --- lector ----------------------------------------------------------

    async def _read_loop(self) -> None:
        try:
            while True:
                raw = await self._ws.recv()
                if isinstance(raw, OversizedMessage):
                    self._dispatch_oversized(raw)
                    continue
                if not isinstance(raw, str):
                    continue
                try:
                    message = json.loads(raw)
                except ValueError:
                    logger.debug("cdp: mensaje no JSON descartado")
                    continue
                if isinstance(message, dict):
                    self._dispatch(message)
        except WebSocketClosed as exc:
            self._lost(exc.reason)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - el lector nunca revienta sin cerrar
            logger.debug("cdp: lector terminó con %s", type(exc).__name__)
            self._lost("reader_failed")
            self._ws.abort()
        finally:
            self._mark_closed()

    def _dispatch_oversized(self, message: OversizedMessage) -> None:
        """Mensaje descartado por tamaño: solo se identifica, nunca se lee entero."""
        if message.opcode != websocket.OP_TEXT:
            return
        found = _BIG_ID.match(message.head)
        if found is not None:
            entry = self._pending.get(int(found.group(1)))
            if entry is not None and not entry[0].done():
                future, method = entry
                future.set_exception(HandsError(
                    "internal", "respuesta CDP demasiado grande", attempted=True,
                    detail={"method": method, "reason": "message_too_big"}))
            return
        found = _BIG_METHOD.match(message.head)
        if found is None:
            logger.debug("cdp: mensaje enorme sin identificar descartado")
            return
        session = _BIG_SESSION.search(message.tail)
        self._dispatch({
            "method": OVERSIZED_EVENT,
            "params": {"method": found.group(1).decode("ascii"), "size": message.size,
                       "head": message.head.decode("utf-8", errors="replace")},
            "sessionId": session.group(1).decode("ascii") if session is not None else None,
        })

    def _dispatch(self, message: dict[str, Any]) -> None:
        if "id" in message:
            entry = self._pending.get(message.get("id"))  # type: ignore[arg-type]
            if entry is None:
                return
            future, method = entry
            if future.done():
                return
            if "error" in message:
                future.set_exception(cdp_error(method, message.get("error")))
            else:
                result = message.get("result")
                future.set_result(result if isinstance(result, dict) else {})
            return
        name = message.get("method")
        if not isinstance(name, str):
            return
        params = message.get("params")
        if not isinstance(params, dict):
            params = {}
        session_id = message.get("sessionId")
        if not isinstance(session_id, str):
            session_id = None
        for listener in list(self._listeners.get(name, ())):
            if listener.session_id is not ANY_SESSION and listener.session_id != session_id:
                continue
            try:
                if listener.with_name:
                    outcome = listener.callback(params, session_id, name)
                else:
                    outcome = listener.callback(params, session_id)
                if inspect.isawaitable(outcome):
                    self.spawn(outcome)
            except Exception as exc:  # noqa: BLE001 - un callback no tumba al lector
                logger.debug("cdp: callback de evento falló con %s", type(exc).__name__)

    def _mark_closed(self) -> None:
        if self._closed:
            return
        self._closed = True
        for msg_id, (future, method) in list(self._pending.items()):
            if not future.done():
                future.set_exception(HandsError(
                    "browser_unavailable", "conexión CDP cerrada", attempted=True,
                    detail={"method": method, "reason": "disconnected"}))
        for stream in list(self._streams):
            stream._wake()
        callbacks, self._close_callbacks = self._close_callbacks, []
        for callback in callbacks:
            try:
                callback()
            except Exception as exc:  # noqa: BLE001
                logger.debug("cdp: callback de cierre falló con %s", type(exc).__name__)

    # --- cierre ----------------------------------------------------------

    async def close(self, *, timeout_s: float = 3.0) -> None:
        """Cierra el WebSocket (acotado), detiene el lector y falla lo pendiente."""
        if self._closing:
            # Otro close() ya está en curso: se espera (acotado) al lector. Una
            # cancelación de ESTE close se propaga (nunca se traga).
            try:
                await asyncio.wait({self._reader}, timeout=timeout_s)
            finally:
                self._mark_closed()
            return
        self._closing = True
        try:
            with contextlib.suppress(Exception):
                await self._ws.close(timeout_s=timeout_s)
            if not self._reader.done():
                await asyncio.wait({self._reader}, timeout=1.0)
        except asyncio.CancelledError:
            self._ws.abort()
            self._reader.cancel()
            self._mark_closed()
            self._cancel_tasks()
            raise
        finally:
            self._ws.abort()
            if not self._reader.done():
                self._reader.cancel()
            self._mark_closed()
        tasks = self._cancel_tasks()
        if tasks:
            with contextlib.suppress(Exception):
                await asyncio.wait(tasks, timeout=1.0)

    def abort(self) -> None:
        """Corte inmediato y síncrono (sin apretón de manos): para limpiezas
        dentro de una cancelación, donde no se puede esperar."""
        self._closing = True
        self._ws.abort()
        if not self._reader.done():
            self._reader.cancel()
        self._mark_closed()
        self._cancel_tasks()

    def _cancel_tasks(self) -> set[asyncio.Task[Any]]:
        tasks = {t for t in self._tasks if not t.done()}
        for task in tasks:
            task.cancel()
        return tasks
