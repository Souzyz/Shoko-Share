"""Servicio HTTP para las gafas: el iPhone envía una foto y recibe el texto
que leerá en voz alta.

Reglas:
- Una foto solo conversa. Todo entra por `ConversationService.handle_photo` o
  `handle_memories`, que no llegan a Manos, recordatorios ni propuestas de memoria.
- La clave se comprueba ANTES de leer el cuerpo, y el cuerpo tiene tope.
- Toda respuesta tiene la misma forma y un `text` que se puede decir en voz
  alta, también los errores.
- Reintentar con el mismo `capture_id` no vuelve a llamar (ni a cobrar): se
  devuelve la respuesta ya obtenida. Ese registro vive solo en memoria.
- Los logs llevan tipos de error, jamás fotos, preguntas ni respuestas.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import logging
import re
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Literal, TypeVar
from uuid import UUID

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import (
    BaseModel, ConfigDict, Field, SecretStr, ValidationError, model_validator,
)

from asuna.config.glasses import GlassesSettings
from asuna.core import limit_notices
from asuna.core.conversation import (
    ConversationReply,
    ConversationService,
    PhotoUnavailableError,
)
from asuna.core.session import InvalidTurnError
from asuna.llm.budget import BudgetService, BudgetUnavailableError
from asuna.llm.providers.base import (
    LLMConnectionError,
    LLMProviderError,
    LLMRateLimitError,
    LLMTimeoutError,
)
from asuna.shared_memory.devices import Device, Devices
from asuna.storage.timefmt import utc_now

logger = logging.getLogger(__name__)

T = TypeVar("T")

CAPTURES_PATH = "/v1/gafas/capturas"
QUESTIONS_PATH = "/v1/gafas/preguntas"
HEALTH_PATH = "/v1/gafas/estado"
JPEG_MAGIC = b"\xff\xd8\xff"
MAX_REMEMBERED = 50
MAX_MEMORIES = 40
# Margen del JSON que rodea a la foto (pregunta, id, claves y fotos anteriores).
JSON_OVERHEAD_BYTES = 80_000

PREGUNTAS = {
    "describir": "¿Qué estoy viendo? Dime lo más útil.",
    "leer": "Lee el texto que se ve; si está en otro idioma, tradúcelo.",
}


class GlassesError(Exception):
    """Fallo con texto listo para decir en voz alta."""

    def __init__(self, http_status: int, code: str, text: str) -> None:
        super().__init__(code)
        self.http_status = http_status
        self.code = code
        self.text = text


class Memory(BaseModel):
    """Una foto anterior: cuándo fue y qué se dijo de ella."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    when: str = Field(min_length=1, max_length=60)
    text: str = Field(min_length=1, max_length=300)

    @property
    def line(self) -> str:
        return f"{self.when}: {self.text}"


class MemoryQuestion(BaseModel):
    """Una pregunta sobre lo que ya vio, sin foto nueva."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    question_id: UUID
    question: str = Field(min_length=1, max_length=1000)
    # De la más nueva a la más vieja.
    memories: tuple[Memory, ...] = Field(min_length=1, max_length=MAX_MEMORIES)


class Capture(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    capture_id: UUID
    mode: Literal["describir", "leer", "preguntar"] = "describir"
    question: str | None = Field(default=None, min_length=1, max_length=1000)
    # JPEG en base64, sin prefijo `data:`.
    photo: str = Field(min_length=1, repr=False)
    # La app sabe recibir un sí o un no, así que la respuesta puede acabar en pregunta.
    follow_up: bool = False
    # Lo que ya vio, por si pregunta por algo de antes. De lo más nuevo a lo más viejo.
    memories: tuple[Memory, ...] = Field(default=(), max_length=MAX_MEMORIES)

    @model_validator(mode="after")
    def _pregunta_coherente(self) -> Capture:
        tiene_pregunta = self.question is not None and bool(self.question.strip())
        if (self.mode == "preguntar") != tiene_pregunta:
            raise ValueError("`question` va con el modo preguntar, y solo con él")
        return self

    @property
    def text(self) -> str:
        return self.question if self.question is not None else PREGUNTAS[self.mode]


class Door:
    """Lo que comparten todas las rutas: la clave y el registro de reintentos."""

    def __init__(self, token: SecretStr, budget: BudgetService | None = None) -> None:
        # Los aparatos con clave propia, si hay memoria compartida.
        self.devices: Devices | None = None
        # Quien espera un cambio deja de esperar cuando el servidor se apaga.
        self.is_closing: Callable[[], bool] = lambda: False
        # Las clases y entregas de estos días, si el iPhone ya las mandó.
        self.week: Callable[[], Awaitable[str | None]] | None = None
        # Busca en sus apuntes; también es de la memoria compartida.
        self.notes: Callable[[str], Awaitable[str | None]] | None = None
        self._expected = b"Bearer " + token.get_secret_value().encode("ascii")
        self.ledger = CaptureLedger()
        # Lo que `/estado` anuncia además de las fotos; cada grupo de rutas añade lo suyo.
        self.features: dict[str, bool] = {}
        self._budget = budget

    def with_heads_up(self, content: dict) -> dict:
        """Añade a la respuesta, una sola vez, que el tope del mes está cerca."""
        if self._budget is not None and self._budget.take_warning():
            content["text"] = f"{content['text']} {limit_notices.ALMOST_SPENT}"
        return content

    def authorize(self, request: Request) -> None:
        received = request.headers.get("authorization", "").encode("latin-1", "replace")
        if not hmac.compare_digest(received, self._expected):
            raise GlassesError(401, "clave_invalida", "El teléfono no está emparejado.")

    async def admit(self, request: Request) -> Device | None:
        """El aparato que llama, o `None` si entró con la clave de siempre."""
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        if self.devices is not None and scheme == "Bearer" and 0 < len(token) <= 200:
            device = await self.devices.find(token)
            if device is not None:
                return device
        self.authorize(request)
        return None

    async def answer(
        self, request: Request, work: Callable[[bytes], Awaitable[dict]],
        limit: int = JSON_OVERHEAD_BYTES,
    ) -> JSONResponse:
        try:
            await self.admit(request)
            return JSONResponse(await work(await read_capped(request, limit)))
        except Exception as error:  # noqa: BLE001 - el teléfono siempre recibe algo que decir
            return failure(error)


class CaptureLedger:
    """Una petición, una llamada. Los fallos no se recuerdan: se reintentan."""

    def __init__(self, limit: int = MAX_REMEMBERED) -> None:
        self._limit = limit
        self._entries: OrderedDict[UUID, tuple[bytes, asyncio.Task]] = OrderedDict()

    async def run(
        self, key: UUID, digest: bytes, work: Callable[[], Awaitable[T]]
    ) -> T:
        entry = self._entries.get(key)
        if entry is not None and not hmac.compare_digest(entry[0], digest):
            raise GlassesError(409, "captura_repetida",
                               "Esa captura ya se usó con otra foto. Toma una nueva.")
        if entry is None:
            task = asyncio.ensure_future(work())
            self._entries[key] = entry = (digest, task)
            task.add_done_callback(lambda done: self._settle(key, done))
            self._trim()
        # Si el iPhone se desconecta, la llamada ya pagada termina igual y el
        # reintento recoge su respuesta.
        return await asyncio.shield(entry[1])

    def _settle(self, key: UUID, task: asyncio.Task) -> None:
        # Consultar la excepción evita el aviso «never retrieved» de asyncio.
        if task.cancelled() or task.exception() is not None:
            self._entries.pop(key, None)

    def _trim(self) -> None:
        for key in [k for k, (_, task) in self._entries.items() if task.done()]:
            if len(self._entries) <= self._limit:
                return
            del self._entries[key]

    async def close(self) -> None:
        pending = [task for _, task in self._entries.values() if not task.done()]
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        self._entries.clear()


async def read_capped(request: Request, limit: int) -> bytes:
    """Lee el cuerpo sin confiar en Content-Length."""
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > limit:
            raise GlassesError(413, "foto_grande", "La foto pesa demasiado.")
    return bytes(body)


def _parse_question(body: bytes) -> MemoryQuestion:
    try:
        asked = MemoryQuestion.model_validate_json(body)
    except ValidationError:
        asked = None
    if asked is None or not asked.question.strip():
        raise GlassesError(422, "peticion_invalida", "No entendí lo que envió el teléfono.")
    return asked


def _parse_capture(body: bytes, max_photo_bytes: int) -> Capture:
    try:
        capture = Capture.model_validate_json(body)
        photo = base64.b64decode(capture.photo, validate=True)
    except (ValidationError, binascii.Error, ValueError):
        raise GlassesError(422, "peticion_invalida",
                           "No entendí lo que envió el teléfono.") from None
    if not photo.startswith(JPEG_MAGIC):
        raise GlassesError(422, "foto_invalida", "La foto llegó dañada. Toma otra.")
    if len(photo) > max_photo_bytes:
        raise GlassesError(413, "foto_grande", "La foto pesa demasiado.")
    return capture


def _spoken_error(error: Exception) -> GlassesError:
    """Traduce los errores de dominio; ninguno lleva contenido al cliente."""
    if isinstance(error, GlassesError):
        return error
    if isinstance(error, InvalidTurnError):
        return GlassesError(422, "pregunta_invalida", "No puedo procesar esa pregunta.")
    if isinstance(error, PhotoUnavailableError):
        return GlassesError(503, "sin_vision", "El modelo configurado no puede ver fotos.")
    notice = limit_notices.notice_for(error)
    if notice is not None:
        code = "contabilidad" if isinstance(error, BudgetUnavailableError) else "presupuesto"
        return GlassesError(503, code, notice)
    if isinstance(error, LLMTimeoutError):
        return GlassesError(504, "tiempo_agotado", "Tardé demasiado. Inténtalo de nuevo.")
    if isinstance(error, LLMRateLimitError):
        return GlassesError(503, "limite_de_tasa", "Hay mucha demanda. Espera un momento.")
    if isinstance(error, LLMConnectionError):
        return GlassesError(502, "sin_conexion", "No pude conectar con el modelo.")
    if isinstance(error, LLMProviderError):
        return GlassesError(502, "proveedor", "El modelo falló. Inténtalo de nuevo.")
    return GlassesError(500, "interno", "Algo falló en Shoko.")


def _error_response(error: GlassesError) -> JSONResponse:
    headers = {"WWW-Authenticate": "Bearer"} if error.http_status == 401 else None
    return JSONResponse({"status": error.code, "text": error.text},
                        status_code=error.http_status, headers=headers)


def split_follow_up(text: str) -> tuple[str, str | None]:
    """Separa la pregunta final. El teléfono la dice aparte y espera la respuesta."""
    match = re.fullmatch(r"(.*[.!?…»\")])\s+(¿[^¿?]+\?)", text.strip(), re.DOTALL)
    return (match[1], match[2]) if match else (text, None)


def split_memory(text: str, count: int) -> tuple[str, int | None]:
    """Quita el «[2]» del principio y dice a qué foto anterior apunta, desde 0."""
    match = re.match(r"\s*\[(\d{1,3})\]\s*", text)
    if match is None or match.end() == len(text):
        return text, None
    number = int(match[1])
    return text[match.end():], number - 1 if 1 <= number <= count else None


def _content(conversation: ConversationService, reply: ConversationReply, memories: int) -> dict:
    # El modelo puede imitar un «[2]» de la plática anterior: se quita siempre.
    text, memory = split_memory(reply.text, memories)
    content = {
        "status": "ok" if reply.complete else "incompleta",
        "text": text,
        "mood": mood_of(conversation),
    }
    if memory is not None:
        content["memory"] = memory
    return content


def mood_of(conversation: ConversationService) -> dict[str, str | int]:
    """Cómo queda Shoko tras contestar; el teléfono lo pinta en su cara."""
    presence = conversation.leer_presencia(utc_now())
    return {"mode": presence.modo.value, "level": presence.intensidad}


def failure(error: Exception) -> JSONResponse:
    spoken = _spoken_error(error)
    if spoken.http_status >= 500:
        logger.warning("Petición de las gafas fallida (%s).", type(error).__name__)
    return _error_response(spoken)


def create_glasses_app(
    conversation: ConversationService,
    settings: GlassesSettings,
    on_close: Callable[[], Awaitable[None]] | None = None,
    budget: BudgetService | None = None,
) -> FastAPI:
    """`on_close` corre al apagar, dentro del ciclo de vida del servidor. Con
    `budget`, Shoko avisa cuando se acerca al tope del mes."""
    if settings.token is None:
        raise ValueError("El servicio de las gafas necesita una clave.")
    max_body = settings.max_photo_bytes * 4 // 3 + JSON_OVERHEAD_BYTES
    door = Door(settings.token, budget)
    ledger = door.ledger

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        try:
            yield
        finally:
            await ledger.close()
            if on_close is not None:
                await on_close()

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.door = door

    async def health(_: bytes) -> dict:
        return {"status": "ok", "photos": conversation.photos_available, **door.features}

    async def capture_photo(body: bytes) -> dict:
        capture = _parse_capture(body, settings.max_photo_bytes)
        digest = hashlib.sha256(
            f"{capture.mode}\0{capture.text}\0{capture.photo}".encode()).digest()
        reply = await ledger.run(
            capture.capture_id, digest,
            lambda: conversation.handle_photo(
                settings.session_id, capture.text, capture.photo,
                asks_back=capture.follow_up,
                memories=tuple(m.line for m in capture.memories)),
        )
        content = _content(conversation, reply, len(capture.memories))
        content["capture_id"] = str(capture.capture_id)
        if capture.follow_up and reply.complete:
            content["text"], question = split_follow_up(content["text"])
            if question is not None:
                content["follow_up"] = question
        return door.with_heads_up(content)

    async def ask_memories(body: bytes) -> dict:
        asked = _parse_question(body)
        reply = await ledger.run(
            asked.question_id, hashlib.sha256(body).digest(),
            lambda: conversation.handle_memories(
                settings.session_id, asked.question, tuple(m.line for m in asked.memories)),
        )
        content = _content(conversation, reply, len(asked.memories))
        content["question_id"] = str(asked.question_id)
        return door.with_heads_up(content)

    @app.get(HEALTH_PATH)
    async def get_health(request: Request) -> JSONResponse:
        return await door.answer(request, health)

    @app.post(CAPTURES_PATH)
    async def post_capture(request: Request) -> JSONResponse:
        return await door.answer(request, capture_photo, max_body)

    @app.post(QUESTIONS_PATH)
    async def post_question(request: Request) -> JSONResponse:
        return await door.answer(request, ask_memories)

    return app
