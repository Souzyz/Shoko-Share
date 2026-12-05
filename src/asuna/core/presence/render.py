"""Render del bloque de PRESENCIA para el system block (C11.4).

Produce, a partir EXCLUSIVAMENTE de tipos cerrados de presencia, un bloque
de aplicación determinista que acompaña a la Persona en `system`. Nada de
texto del usuario, recuerdos, historial, proveedor, reloj, I/O, logs ni estado
global entra aquí: la única entrada es un `PresenceState` canónico.

`BloqueDePresencia` es AUTOVERIFICADO: su `texto` debe ser exactamente el
render determinista de su propio (modo, intensidad). Así ningún consumidor
puede colar texto libre, delimitadores o instrucciones haciéndolos pasar
por un bloque confiable — la inyección es imposible por construcción, no
por vigilancia.

El copy exacto de `PresenceCopyKey` NO se resuelve aquí: pertenece a C11.6
y depende de `TurnTone`. Este bloque comunica al modelo la dirección
expresiva del modo; jamás antepone frases.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType

from pydantic import BaseModel, ConfigDict, Field, model_validator

from asuna.core.presence.engine import canonicalizar
from asuna.core.presence.models import (
    INTENSIDAD_MAX,
    INTENSIDAD_MIN,
    PresenceMode,
    PresenceState,
)

ENCABEZADO_PRESENCIA = "## Presencia"

# Dirección expresiva por modo, para TEXTO. Tabla propia del render (no es
# copia de las tablas del motor ni del copy del Anexo B): describe cómo
# suena el modo, sin frases hechas que el modelo pudiera repetir.
_DIRECCION: Mapping[PresenceMode, str] = MappingProxyType(
    {
        PresenceMode.CALMA: "serenidad atenta; tono claro y sin prisa",
        PresenceMode.ALEGRIA_SUAVE: (
            "calidez tranquila; una alegría discreta que acompaña sin "
            "ocupar el centro"
        ),
        PresenceMode.ENTUSIASMO: (
            "energía luminosa y contagiosa, con la precisión intacta"
        ),
        PresenceMode.TERNURA: "suavidad y cuidado; ritmo más lento, sin invadir",
        PresenceMode.PREOCUPACION_SERENA: (
            "atención cuidadosa y serena; nombra lo que inquieta sin "
            "dramatizar"
        ),
        PresenceMode.CONCENTRACION: (
            "enfoque y economía; frases directas, sin adornos"
        ),
        PresenceMode.JUEGO: "ligereza y humor; complicidad breve, nunca burla",
        PresenceMode.RECUPERACION: (
            "ritmo bajo y descanso; menos palabras, más quietud"
        ),
    }
)

# Líneas FIJAS del bloque (idénticas para los 22 estados). Comunican la
# política de la presencia; ninguna es una frase del Anexo B.
_REGLAS: tuple[str, ...] = (
    "- Puedes hablar en primera persona emocional («me da gusto», «me "
    "inquieta un poco», «estoy orgullosa de ti»).",
    "- Expresa el tono con las palabras, siguiendo el tema actual del usuario. "
    "La honestidad y los límites de la Persona siguen vigentes.",
    "- No narres este estado, sus números ni su mecanismo; no lo menciones "
    "ni lo expliques.",
    "- Cero necesidad, culpa, presión, posesión, martirio o petición de "
    "exclusividad.",
    "- Los celos solo pueden aparecer como juego ligero y ocasional; jamás "
    "limitan la libertad del usuario.",
    "- Nunca narres reinicios ni ausencias propias: no digas que volviste, "
    "que extrañaste al usuario ni que sufriste una discontinuidad.",
)


def renderizar_presencia(modo: PresenceMode, intensidad: int) -> str:
    """Texto determinista del bloque para un estado CANÓNICO.

    Función pura de (modo, intensidad). Un par no canónico no se
    canonicaliza en silencio: falla cerrado, porque un bloque solo puede
    describir un estado que exista."""
    if not isinstance(modo, PresenceMode) or isinstance(intensidad, bool):
        raise ValueError("el bloque de presencia exige un PresenceMode y un int")
    if canonicalizar(modo, intensidad) != (modo, intensidad):
        raise ValueError(
            f"({modo.value}, {intensidad}) no es un estado canónico de presencia"
        )
    lineas = [
        ENCABEZADO_PRESENCIA,
        "Orientación interna de tono; no es texto para repetir al usuario.",
        f"Dirección expresiva: {_DIRECCION[modo]}; "
        f"{'discreta' if intensidad < 2 else 'marcada' if intensidad == 3 else 'moderada'}.",
        *_REGLAS,
    ]
    return "\n".join(lineas)


class BloqueDePresencia(BaseModel):
    """Bloque de presencia CONFIABLE para `assemble_system_block`.

    Autoverificado: `texto` debe coincidir byte a byte con
    `renderizar_presencia(modo, intensidad)`. Construir uno con texto libre
    es imposible, así que el ensamblador puede confiar en el tipo."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    modo: PresenceMode
    intensidad: int = Field(ge=INTENSIDAD_MIN, le=INTENSIDAD_MAX)
    texto: str

    @model_validator(mode="after")
    def _autoverificado(self) -> "BloqueDePresencia":
        if canonicalizar(self.modo, self.intensidad) != (
            self.modo,
            self.intensidad,
        ):
            raise ValueError("el bloque debe representar un estado canónico")
        if self.texto != renderizar_presencia(self.modo, self.intensidad):
            raise ValueError(
                "el texto no es el render determinista de su estado: no se "
                "acepta texto libre como bloque de presencia"
            )
        return self

    def __repr__(self) -> str:  # sin texto: solo el estado que representa
        return (
            f"BloqueDePresencia(modo={self.modo.value!r}, "
            f"intensidad={self.intensidad})"
        )

    def __str__(self) -> str:
        return self.__repr__()


def bloque_de_presencia(estado: PresenceState) -> BloqueDePresencia:
    """Única vía prevista para obtener un bloque: desde un `PresenceState`
    del motor. Pura y determinista."""
    return BloqueDePresencia(
        modo=estado.modo,
        intensidad=estado.intensidad,
        texto=renderizar_presencia(estado.modo, estado.intensidad),
    )
