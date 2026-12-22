"""Servicio HTTP para las gafas: el iPhone envía una foto y recibe el texto
que leerá en voz alta.

Reglas:
- Solo conversa. Todo entra por `ConversationService.handle_photo`, que no
  llega a Manos, recordatorios ni propuestas de memoria.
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
from typing import Literal
from uuid import UUID

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from asuna.config.glasses import GlassesSettings
from asuna.core.conversation import (
    ConversationReply,
    ConversationService,
    PhotoUnavailableError,
)
from asuna.core.session import InvalidTurnError
from asuna.llm.budget import BudgetExceededError, BudgetUnavailableError
from asuna.llm.providers.base import (
    LLMConnectionError,
    LLMProviderError,
    LLMRateLimitError,
    LLMTimeoutError,
)
from asuna.storage.timefmt import utc_now

logger = logging.getLogger(__name__)

CAPTURES_PATH = "/v1/gafas/capturas"
HEALTH_PATH = "/v1/gafas/estado"
JPEG_MAGIC = b"\xff\xd8\xff"
MAX_REMEMBERED = 50
# Margen del JSON que rodea a la foto (pregunta, id y claves).
JSON_OVERHEAD_BYTES = 20_000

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


class Capture(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    capture_id: UUID
    mode: Literal["describir", "leer", "preguntar"] = "describir"
    question: str | None = Field(default=None, min_length=1, max_length=1000)
    # JPEG en base64, sin prefijo `data:`.
    photo: str = Field(min_length=1, repr=False)
    # La app sabe recibir un sí o un no, así que la respuesta puede acabar en pregunta.
    follow_up: bool = False

    @model_validator(mode="after")
    def _pregunta_coherente(self) -> Capture:
        tiene_pregunta = self.question is not None and bool(self.question.strip())
        if (self.mode == "preguntar") != tiene_pregunta:
            raise ValueError("`question` va con el modo preguntar, y solo con él")
        return self

    @property
    def text(self) -> str:
        return self.question if self.question is not None else PREGUNTAS[self.mode]


class CaptureLedger:
    """Una captura, una llamada. Los fallos no se recuerdan: se reintentan."""

    def __init__(self, limit: int = MAX_REMEMBERED) -> None:
        self._limit = limit
        self._entries: OrderedDict[UUID, tuple[bytes, asyncio.Task]] = OrderedDict()

    async def run(
        self, key: UUID, digest: bytes, work: Callable[[], Awaitable[ConversationReply]]
    ) -> ConversationReply:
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


async def _read_capped(request: Request, limit: int) -> bytes:
    """Lee el cuerpo sin confiar en Content-Length."""
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > limit:
            raise GlassesError(413, "foto_grande", "La foto pesa demasiado.")
    return bytes(body)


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
    if isinstance(error, BudgetExceededError):
        return GlassesError(503, "presupuesto", "Se acabó el presupuesto por ahora.")
    if isinstance(error, BudgetUnavailableError):
        return GlassesError(503, "contabilidad",
                            "Hay un problema con el registro de gastos. Revísalo en Shoko.")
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


def _mood(conversation: ConversationService) -> dict[str, str | int]:
    """Cómo queda Shoko tras contestar; el teléfono lo pinta en su cara."""
    presence = conversation.leer_presencia(utc_now())
    return {"mode": presence.modo.value, "level": presence.intensidad}


def create_glasses_app(
    conversation: ConversationService,
    settings: GlassesSettings,
    on_close: Callable[[], Awaitable[None]] | None = None,
) -> FastAPI:
    """`on_close` corre al apagar, dentro del ciclo de vida del servidor."""
    if settings.token is None:
        raise ValueError("El servicio de las gafas necesita una clave.")
    expected = b"Bearer " + settings.token.get_secret_value().encode("ascii")
    max_body = settings.max_photo_bytes * 4 // 3 + JSON_OVERHEAD_BYTES
    ledger = CaptureLedger()

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        try:
            yield
        finally:
            await ledger.close()
            if on_close is not None:
                await on_close()

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

    def authorize(request: Request) -> None:
        received = request.headers.get("authorization", "").encode("latin-1", "replace")
        if not hmac.compare_digest(received, expected):
            raise GlassesError(401, "clave_invalida", "El teléfono no está emparejado.")

    @app.get(HEALTH_PATH)
    async def health(request: Request) -> JSONResponse:
        try:
            authorize(request)
        except GlassesError as error:
            return _error_response(error)
        return JSONResponse({"status": "ok", "photos": conversation.photos_available})

    @app.post(CAPTURES_PATH)
    async def capture_photo(request: Request) -> JSONResponse:
        try:
            authorize(request)
            body = await _read_capped(request, max_body)
            capture = _parse_capture(body, settings.max_photo_bytes)
            digest = hashlib.sha256(
                f"{capture.mode}\0{capture.text}\0{capture.photo}".encode()).digest()
            reply = await ledger.run(
                capture.capture_id, digest,
                lambda: conversation.handle_photo(
                    settings.session_id, capture.text, capture.photo,
                    asks_back=capture.follow_up),
            )
        except Exception as error:  # noqa: BLE001 - el teléfono siempre recibe algo que decir
            spoken = _spoken_error(error)
            if spoken.http_status >= 500:
                logger.warning("Captura de las gafas fallida (%s).", type(error).__name__)
            return _error_response(spoken)
        text, question = reply.text, None
        if capture.follow_up and reply.complete:
            text, question = split_follow_up(text)
        content = {
            "status": "ok" if reply.complete else "incompleta",
            "text": text,
            "capture_id": str(capture.capture_id),
            "mood": _mood(conversation),
        }
        if question is not None:
            content["follow_up"] = question
        return JSONResponse(content)

    return app
