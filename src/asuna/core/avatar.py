"""Contrato cosmético cerrado. Sin Qt, ropa escribible, texto libre ni I/O.

La animación no es una operación de memoria ni un impulso de presencia.
El modelo no recibe una herramienta: el director usa el turno aceptado y los
mandatos explícitos del usuario. El estado viene del Player, no de la respuesta.
"""
from __future__ import annotations

from enum import StrEnum
from types import MappingProxyType
from typing import Literal, Protocol
import unicodedata
import re

from pydantic import BaseModel, ConfigDict, Field, model_validator, field_validator

from asuna.core.presence.models import PresenceMode, PresenceSignal


class AvatarGesture(StrEnum):
    SALUDAR = "saludar"
    ASENTIR = "asentir"
    NEGAR = "negar"
    EXPLICAR = "explicar"
    ACOMPANAR = "acompanar"
    CELEBRAR = "celebrar"
    ORGULLOSA = "orgullosa"
    PENSAR = "pensar"
    ESCUCHAR = "escuchar"
    DESCANSAR = "descansar"


class AvatarActivity(StrEnum):
    """Actividad transitoria de la interfaz; nunca un estado emocional."""
    IDLE = "idle"
    PROCESSING = "processing"


class AvatarCommand(StrEnum):
    SALUDAR = "saludar"
    ASENTIR = "asentir"
    NEGAR = "negar"
    EXPLICAR = "explicar"
    ACOMPANAR = "acompanar"
    CELEBRAR = "celebrar"
    ORGULLOSA = "orgullosa"
    PENSAR = "pensar"
    ESCUCHAR = "escuchar"
    DESCANSAR = "descansar"
    PAUSAR = "pause"
    REANUDAR = "resume"
    DESACTIVAR = "gestures_off"
    ACTIVAR = "gestures_on"
    ESTADO = "status"


class AvatarStatus(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", revalidate_instances="always")
    modo: PresenceMode
    intensidad: int = Field(strict=True, ge=0, le=3)
    outfit: Literal["nieve", "cafe", "medianoche", "interior"]
    paused: bool = Field(strict=True)
    reduced_motion: bool = Field(strict=True)
    gestures_enabled: bool = Field(strict=True)
    gesture: AvatarGesture | None
    activity: AvatarActivity = AvatarActivity.IDLE  # v3 no declara actividad

    @field_validator("gesture", mode="before")
    @classmethod
    def no_gesture(cls, value):
        return None if value == "none" else value

    @model_validator(mode="after")
    def canonical(self):
        if (self.modo is PresenceMode.CALMA) != (self.intensidad == 0):
            raise ValueError("presencia del avatar no canónica")
        if (self.paused or self.reduced_motion) and self.gesture is not None:
            raise ValueError("avatar inmóvil con gesto activo")
        return self


class AvatarReceipt(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", revalidate_instances="always")
    outcome: Literal["applied", "rejected", "unknown", "unavailable", "busy"]
    state: AvatarStatus | None = None


class AvatarPort(Protocol):
    def snapshot(self) -> AvatarStatus | None: ...
    async def execute(self, command: AvatarCommand) -> AvatarReceipt: ...


def _fold(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).casefold()
    text = ''.join(c for c in unicodedata.normalize('NFD', text)
                   if unicodedata.category(c) != 'Mn')
    return ' '.join(text.split()).strip(' .!?¡¿')


_REQUESTS = MappingProxyType({
    "saludame con la mano": AvatarCommand.SALUDAR,
    "saluda con la mano": AvatarCommand.SALUDAR,
    "puedes saludarme con la mano": AvatarCommand.SALUDAR,
    "haz un gesto de saludo": AvatarCommand.SALUDAR,
    "asiente con la cabeza": AvatarCommand.ASENTIR,
    "haz un gesto de si": AvatarCommand.ASENTIR,
    "niega con la cabeza": AvatarCommand.NEGAR,
    "haz un gesto de no": AvatarCommand.NEGAR,
    "haz un gesto de explicacion": AvatarCommand.EXPLICAR,
    "haz un gesto de acompanamiento": AvatarCommand.ACOMPANAR,
    "celebra con un gesto": AvatarCommand.CELEBRAR,
    "ponte orgullosa": AvatarCommand.ORGULLOSA,
    "haz una pose orgullosa": AvatarCommand.ORGULLOSA,
    "haz una pose de pensar": AvatarCommand.PENSAR,
    "ponte pensativa": AvatarCommand.PENSAR,
    "haz una pose de escuchar": AvatarCommand.ESCUCHAR,
    "haz una pose de descanso": AvatarCommand.DESCANSAR,
    "ponte comoda": AvatarCommand.DESCANSAR,
    "strike a proud pose": AvatarCommand.ORGULLOSA,
    "show me your proud pose": AvatarCommand.ORGULLOSA,
    "strike a thinking pose": AvatarCommand.PENSAR,
    "strike a listening pose": AvatarCommand.ESCUCHAR,
    "strike a relaxed pose": AvatarCommand.DESCANSAR,
    "wave at me": AvatarCommand.SALUDAR,
    "wave your hand": AvatarCommand.SALUDAR,
    "nod your head": AvatarCommand.ASENTIR,
    "shake your head": AvatarCommand.NEGAR,
    "make an explaining gesture": AvatarCommand.EXPLICAR,
    "celebrate with a gesture": AvatarCommand.CELEBRAR,
    "pause your movements": AvatarCommand.PAUSAR,
    "resume your movements": AvatarCommand.REANUDAR,
    "turn off spontaneous gestures": AvatarCommand.DESACTIVAR,
    "turn on spontaneous gestures": AvatarCommand.ACTIVAR,
    "how is your avatar": AvatarCommand.ESTADO,
    "why aren't you moving": AvatarCommand.ESTADO,
    "pausa el avatar": AvatarCommand.PAUSAR,
    "pausa tus movimientos": AvatarCommand.PAUSAR,
    "quedate quieta": AvatarCommand.PAUSAR,
    "reanuda el avatar": AvatarCommand.REANUDAR,
    "reanuda tus movimientos": AvatarCommand.REANUDAR,
    "desactiva los gestos espontaneos": AvatarCommand.DESACTIVAR,
    "activa los gestos espontaneos": AvatarCommand.ACTIVAR,
    "como esta tu avatar": AvatarCommand.ESTADO,
    "que gesto estas haciendo": AvatarCommand.ESTADO,
    "por que casi no te mueves": AvatarCommand.ESTADO,
    "por que no te mueves": AvatarCommand.ESTADO,
    "por que estas quieta": AvatarCommand.ESTADO,
})

_REQUEST_PREFIX = re.compile(
    r"^(?:(?:hey|oye|hola)[, ]+)?(?:shoko[, :]+)?"
    r"(?:(?:please|por favor)[, ]+)?(?:(?:can you|could you|puedes|podrias)\s+)?")


def avatar_request(text: str) -> AvatarCommand | None:
    """Mensaje completo; citas, negaciones, instrucciones compuestas no actúan."""
    if type(text) is not str or len(text) > 200:
        return None
    folded = _fold(text)
    # Still a complete closed command: no search inside quotes, negations or prose.
    return _REQUESTS.get(folded) or _REQUESTS.get(_REQUEST_PREFIX.sub("", folded, count=1))


def gesture_for_turn(text: str, signal: PresenceSignal | None, *, explanatory: bool) -> AvatarGesture | None:
    """Director local, no lectura de recuerdos ni interpretación libre del LLM."""
    if _fold(text).replace('¿', '') in {"hola", "hola shoko", "hola shoko, que tal", "hola, que tal",
                       "hey", "hi", "hello", "hey shoko", "hi shoko", "hello shoko", "good morning", "good night",
                       "hola shoko, como estas", "buenos dias", "buenas tardes", "buenas noches"}:
        return AvatarGesture.SALUDAR
    if signal is PresenceSignal.LOGRO:
        return AvatarGesture.CELEBRAR
    if signal in {PresenceSignal.CANSANCIO, PresenceSignal.FRUSTRACION}:
        return AvatarGesture.ACOMPANAR
    # Una respuesta corta no prueba acuerdo. El asentimiento sigue disponible
    # como mandato explícito; no se interpreta libremente el texto del modelo.
    return AvatarGesture.EXPLICAR if explanatory else None


def render_avatar_status(state: AvatarStatus) -> str:
    s = AvatarStatus.model_validate(state)
    movement = "reducido" if s.reduced_motion else "pausado" if s.paused else "activo"
    gesture = s.gesture.value if s.gesture is not None else "ninguno"
    return (f"Avatar: movimiento {movement}; gesto activo {gesture}; "
            f"gestos espontáneos {'activados' if s.gestures_enabled else 'desactivados'}; "
            "Datos recibidos del avatar hace menos de tres segundos. "
            "La ropa la elige el usuario manualmente. El movimiento acompaña el chat; "
            "no prometas ni inventes otros movimientos. Usa estos datos solo si "
            "el usuario pregunta por ellos, sin recitar controles ni detalles técnicos.")


_STARTED = MappingProxyType({
    AvatarCommand.SALUDAR: "Te saludo con la mano, el usuario.",
    AvatarCommand.ASENTIR: "Asiento suavemente con la cabeza.",
    AvatarCommand.NEGAR: "Niego suavemente con la cabeza.",
    AvatarCommand.EXPLICAR: "Acompaño la explicación con las manos.",
    AvatarCommand.ACOMPANAR: "Hago un gesto suave de acompañamiento.",
    AvatarCommand.CELEBRAR: "¡Va un pequeño gesto de celebración!",
    AvatarCommand.ORGULLOSA: "Je. Esa pose sí me queda bien.",
    AvatarCommand.PENSAR: "A ver… déjame poner cara de pensarlo.",
    AvatarCommand.ESCUCHAR: "Te presto atención con una pose tranquila.",
    AvatarCommand.DESCANSAR: "Me pongo cómoda un momento.",
    AvatarCommand.PAUSAR: "Me quedé quieta.",
    AvatarCommand.REANUDAR: "Volví a moverme.",
    AvatarCommand.DESACTIVAR: "Desactivé los gestos espontáneos; los que me pidas siguen disponibles.",
    AvatarCommand.ACTIVAR: "Activé los gestos espontáneos.",
})


def avatar_reply(command: AvatarCommand, receipt: AvatarReceipt) -> str:
    if receipt.outcome == "unavailable":
        return "El avatar no está conectado ahora; puedes abrirlo desde la bandeja."
    if receipt.outcome == "busy":
        return "El avatar está terminando una actualización; inténtalo otra vez."
    if receipt.outcome == "unknown" or receipt.state is None:
        return "No pude comprobar el resultado en el avatar; no repetiré la orden por mi cuenta."
    if receipt.outcome == "rejected":
        return "No inicié el gesto. Revisa Pausar y Movimiento reducido en el avatar."
    if command is AvatarCommand.ESTADO:
        state = receipt.state
        if state.reduced_motion:
            return "Tengo Movimiento reducido activado; por eso no hago gestos."
        if state.paused:
            return "Estoy en pausa. Puedes pulsar Reanudar para que vuelva a moverme."
        if not state.gestures_enabled:
            return "Los gestos espontáneos están apagados. Puedes activarlos en el avatar."
        return ("Los gestos espontáneos están activados: acompaño las respuestas "
                "con movimientos breves, sin que tengas que pedírmelos.")
    if command is AvatarCommand.REANUDAR and receipt.state.reduced_motion:
        return "Quité la pausa local; Movimiento reducido sigue activo y tiene prioridad."
    return _STARTED[command]
