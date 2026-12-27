"""Rutas de la app del iPhone más allá de las fotos: platicar con Shoko y
gobernar lo que recuerda.

Reglas, además de las de `glasses`:
- Es la misma plática que la de las gafas: comparten sesión, así que lo que se
  vio con ellas se puede seguir hablando por escrito.
- El chat entra por `ConversationService.handle`, compuesto con
  `build_app(for_phone=True)`: sin Manos y sin crear recordatorios.
- Shoko propone y el usuario decide: un recuerdo solo se guarda, corrige u
  olvida con una petición suya que nombra id y versión.
- Lo privado viaja velado en la lista; su contenido sale solo al pedirlo.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Awaitable, Callable
from datetime import tzinfo
from typing import TypeVar
from uuid import UUID

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from asuna.core.conversation import ConversationService
from asuna.core.memory.capability import SUGGESTION_HEAD
from asuna.core.phone import PhoneTurn
from asuna.interfaces.api.glasses import Door, GlassesError, mood_of
from asuna.interfaces.presentation.dtos import MemoryProposalDTO
from asuna.interfaces.presentation.facade import PresentationFacade
from asuna.interfaces.presentation.refs import CandidateRef, PendingActionRef
from asuna.interfaces.presentation.results import CommandStatus

logger = logging.getLogger(__name__)

MESSAGES_PATH = "/v1/shoko/mensajes"
PROPOSALS_PATH = "/v1/shoko/propuestas"
MEMORIES_PATH = "/v1/shoko/recuerdos"
SHOW_PATH = MEMORIES_PATH + "/ver"
CORRECT_PATH = MEMORIES_PATH + "/corregir"
FORGET_PATH = MEMORIES_PATH + "/olvidar"
# El inventario recorta las etiquetas a este largo.
LABEL_CHARS = 80

Body = TypeVar("Body", bound=BaseModel)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


class Message(_Strict):
    message_id: UUID
    text: str = Field(min_length=1, max_length=8000, repr=False)
    # La respuesta se leerá en voz alta.
    spoken: bool = False
    # Alguien más va a oír la respuesta.
    company: bool = False
    # Lo manda el farol: qué oyó y qué tiene puesto. Con esto Shoko le puede aclarar una orden.
    lantern: str | None = Field(default=None, max_length=2000, repr=False)
    # Lo manda la app si sabe leer una ficha: lo último que apuntó y lo que contestó sin el modelo.
    app: str | None = Field(default=None, max_length=2000, repr=False)
    # False: en la app está apagado «Proponerme qué recordar».
    suggest_memory: bool = True


class Decision(_Strict):
    id: str = Field(min_length=1, max_length=200)
    version: int = Field(ge=0)
    accept: bool


class MemoryRef(_Strict):
    id: str = Field(min_length=1, max_length=200)
    version: int = Field(ge=0)
    # El segundo sí que piden los datos muy sensibles.
    sure: bool = False

    @property
    def candidate(self) -> CandidateRef:
        # El núcleo valida por id y versión; lo demás son metadatos de pantalla.
        return CandidateRef(
            memory_id=self.id, row_version=self.version, sensitivity="", category="")


class Correction(MemoryRef):
    text: str = Field(min_length=1, max_length=2000, repr=False)


_UNAVAILABLE = (503, "sin_memoria", "Ahora no puedo tocar mis recuerdos. Revisa la clave "
                                    "maestra en la Raspberry.")
_CHANGED = (409, "cambio", "Ese recuerdo cambió. Actualiza la lista.")
_GONE = (404, "no_esta", "Ese recuerdo ya no está.")

_COMMAND_ERRORS: dict[CommandStatus, tuple[int, str, str]] = {
    CommandStatus.STALE: _CHANGED,
    CommandStatus.OBSOLETE: _CHANGED,
    CommandStatus.GONE: _GONE,
    CommandStatus.EXPIRED: _CHANGED,
}
_CORRECTION_ERRORS: dict[str, tuple[int, str, str]] = {
    "stale": _CHANGED,
    "gone": _GONE,
    "credential_rejected": (422, "credencial", "Eso parece una contraseña. No la guardo."),
    "invalid_content": (422, "texto_invalido", "No pude guardar ese texto. Escríbelo de otra forma."),
    "rate_limited": (429, "muchos_cambios", "Van muchos cambios seguidos. Espera un rato."),
    "pending_exists": (409, "a_medias", "Hay otra corrección a medias. Inténtalo en un momento."),
}


def _parse(model: type[Body], body: bytes) -> Body:
    try:
        return model.model_validate_json(body)
    except ValidationError:
        raise GlassesError(
            422, "peticion_invalida", "No entendí lo que envió el teléfono.") from None


def _check(status: CommandStatus) -> None:
    if status is not CommandStatus.OK:
        raise GlassesError(*_COMMAND_ERRORS.get(status, _UNAVAILABLE))


def split_proposal(text: str, lines: tuple[str, ...]) -> str:
    """Quita del texto la vista previa que la app ya enseña en una tarjeta."""
    if not lines:
        return text
    before, found, _ = text.partition("\n".join(lines))
    if not found:
        return text
    return before.rstrip().removesuffix(SUGGESTION_HEAD).rstrip()


def _card(proposal: MemoryProposalDTO) -> dict:
    return {
        "id": proposal.ref.action_id,
        "version": proposal.ref.row_version,
        "kind": proposal.ref.action_kind,
        "text": proposal.contenido,
        "class": proposal.clase,
        "sensitive": proposal.sensibilidad in ("private", "highly_sensitive"),
        "last_step": proposal.ultimo_paso,
    }


def add_shoko_routes(
    app: FastAPI,
    conversation: ConversationService,
    facade: PresentationFacade,
    session_id: str,
    *,
    memories: bool,
    zone: tzinfo | None = None,
) -> None:
    """Añade el chat y los recuerdos al servicio de `create_glasses_app`. Con
    `zone`, la hora de la casa, el modelo sabe qué hora es."""
    door: Door = app.state.door
    door.features.update(chat=True, memories=memories)

    async def week() -> str | None:
        try:
            return await door.week() if door.week is not None else None
        except Exception as error:  # noqa: BLE001 - sin su semana también se puede platicar
            logger.warning("No se pudo leer la semana (%s).", type(error).__name__)
            return None

    async def find_notes(question: str) -> str | None:
        try:
            return await door.notes(question) if door.notes is not None else None
        except Exception as error:  # noqa: BLE001 - sin sus apuntes también se puede platicar
            logger.warning("No se pudo buscar en los apuntes (%s).", type(error).__name__)
            return None

    async def talk(message: Message) -> dict:
        reply = await conversation.handle(
            session_id, message.text,
            phone=PhoneTurn(
                suggest_memory=message.suggest_memory, spoken=message.spoken,
                company=message.company, zone=zone, lantern=message.lantern, app=message.app,
                # Con alguien más no se manda: lo que el modelo no sabe no lo puede decir.
                week=None if message.company else await week(),
                find_notes=None if message.company or door.notes is None else find_notes))
        content = {
            "status": "ok" if reply.complete else "incompleta",
            "text": reply.text,
            "mood": mood_of(conversation),
            "message_id": str(message.message_id),
        }
        if not reply.llm_called:
            # La armó el servidor, sin modelo: el farol no la dice en voz alta si hay alguien más.
            content["fixed"] = True
        proposal = await facade.get_memory_proposal(session_id)
        if proposal is not None:
            content["text"] = split_proposal(reply.text, proposal.lineas)
            content["proposal"] = _card(proposal)
        return door.with_heads_up(content)

    async def send_message(body: bytes) -> dict:
        message = _parse(Message, body)
        # Lo que lo acompaña cambia de un intento a otro: solo el mensaje dice si es el mismo.
        same = message.model_dump_json(exclude={"lantern", "app"}).encode()
        return await door.ledger.run(
            message.message_id, hashlib.sha256(same).digest(), lambda: talk(message))

    async def decide(body: bytes) -> dict:
        decision = _parse(Decision, body)
        ref = PendingActionRef(
            capability_kind="memory", session_id=session_id, action_id=decision.id,
            row_version=decision.version, action_kind="create")
        if not decision.accept:
            result = await facade.reject_pending_action(ref)
            # Si ya no está, tampoco se guardó: es lo que se pidió.
            if result.status is not CommandStatus.STALE:
                _check(result.status)
            return {"status": "ok", "text": "Va, no lo guardo."}
        result = await facade.confirm_pending_action(ref)
        if result.status is CommandStatus.REINFORCE_NEEDED:
            proposal = await facade.get_memory_proposal(session_id)
            if proposal is not None:
                return {"status": "confirmar", "proposal": _card(proposal),
                        "text": "Es un dato muy personal. ¿Lo guardo de todos modos?"}
        if result.status is CommandStatus.DUPLICATE:
            return {"status": "ok", "text": "Eso ya lo recordaba."}
        if result.status is CommandStatus.STALE:
            raise GlassesError(409, "propuesta_vencida", "Esa propuesta ya no está. Pídemelo otra vez.")
        _check(result.status)
        return {"status": "ok", "text": "Listo, ya lo recuerdo."}

    async def list_memories(_: bytes) -> dict:
        if not memories:
            raise GlassesError(*_UNAVAILABLE)
        items = []
        for group in await facade.get_memory_inventory():
            for row in group.filas:
                text = None if row.protegido else row.etiqueta
                if text is not None and len(text) >= LABEL_CHARS:
                    shown = await facade.reveal_memory(row.candidate)
                    if shown.detalle is not None:
                        text = shown.detalle.contenido
                items.append({
                    "id": row.candidate.memory_id, "version": row.candidate.row_version,
                    "class": row.clase, "category": row.candidate.category,
                    "date": row.fecha_iso, "text": text})
        # De lo más nuevo a lo más viejo, sin importar la categoría.
        items.sort(key=lambda item: item["date"], reverse=True)
        return {"status": "ok", "memories": items}

    async def show_memory(body: bytes) -> dict:
        asked = _parse(MemoryRef, body)
        result = await facade.reveal_memory(asked.candidate, reinforced_ok=asked.sure)
        if result.status is CommandStatus.REINFORCE_NEEDED:
            return {"status": "confirmar", "text": "Es un dato muy personal. ¿Lo muestro?"}
        _check(result.status)
        assert result.detalle is not None
        return {"status": "ok", "text": result.detalle.contenido}

    async def correct_memory(body: bytes) -> dict:
        asked = _parse(Correction, body)
        proposed = await facade.propose_memory_correction(
            asked.candidate, asked.text, interrumpe=False)
        if proposed.tarjeta is None:
            raise GlassesError(*_CORRECTION_ERRORS.get(proposed.kind, _UNAVAILABLE))
        # Guardar en la app ya es el sí a este texto exacto.
        result = await facade.confirm_pending_action(proposed.tarjeta.ref)
        if result.status is CommandStatus.REINFORCE_NEEDED and result.tarjeta is not None:
            if not asked.sure:
                await facade.cancel_memory_correction()
                return {"status": "confirmar",
                        "text": "Es un dato muy personal. ¿Lo guardo de todos modos?"}
            result = await facade.confirm_pending_action(result.tarjeta.ref)
        if result.status is CommandStatus.DUPLICATE:
            raise GlassesError(409, "repetido", "Ya tengo otro recuerdo igual.")
        _check(result.status)
        return {"status": "ok", "text": "Listo, lo corregí."}

    async def forget_memory(body: bytes) -> dict:
        status = await facade.forget_memory(_parse(MemoryRef, body).candidate)
        # Un reintento tras perder la respuesta: ya no está, que es lo que se pidió.
        if status is not CommandStatus.GONE:
            _check(status)
        return {"status": "ok", "text": "Listo, lo olvidé."}

    def serve(method: str, path: str, work: Callable[[bytes], Awaitable[dict]]) -> None:
        async def endpoint(request: Request) -> JSONResponse:
            return await door.answer(request, work)

        app.add_api_route(path, endpoint, methods=[method])

    serve("POST", MESSAGES_PATH, send_message)
    serve("POST", PROPOSALS_PATH, decide)
    serve("GET", MEMORIES_PATH, list_memories)
    serve("POST", SHOW_PATH, show_memory)
    serve("POST", CORRECT_PATH, correct_memory)
    serve("POST", FORGET_PATH, forget_memory)
