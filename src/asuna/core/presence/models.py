"""Modelos del estado de presencia de Shoko (C11.1, contrato v1.2+addendum).

La presencia es la emoción NARRATIVA del personaje: un valor tipado del
núcleo, jamás del proveedor ni de la vista. Reglas de este módulo:

- Todos los enums son CERRADOS: sin texto libre, sin razones, sin contenido
  del usuario. La señal (`PresenceSignal`) transporta intención semántica pura;
  el léxico que la produce llega en C11.2 y vive en otro módulo.
- `PresenceState` es frozen, estricto y con `extra="forbid"`; su repr/str
  muestran SOLO modo e intensidad — nunca origen ni timestamps (v1.2 §4.5).
- La intensidad es un entero 0..3 validado en el campo (equivalente
  estricto de un `PresenceIntensity` dedicado, permitido por la orden).
- Los timestamps se normalizan a UTC al construir; un naïve no construye.
- `TurnTone` es EFÍMERO: existe solo durante la composición de una
  respuesta y NO forma parte del estado (v1.2 §1.2).
- Aquí no hay Vínculo, estado técnico, proveedor, recuerdos ni scheduler.
"""

from __future__ import annotations

import enum
from datetime import datetime, timezone

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

INTENSIDAD_MIN = 0
INTENSIDAD_MAX = 3


class PresenceMode(str, enum.Enum):
    """Los ocho modos del espacio canónico (v1.2 §8). Ira, desprecio,
    miedo y desolación NO existen: la garantía es estructural."""

    CALMA = "calma"
    ALEGRIA_SUAVE = "alegria_suave"
    ENTUSIASMO = "entusiasmo"
    TERNURA = "ternura"
    PREOCUPACION_SERENA = "preocupacion_serena"
    CONCENTRACION = "concentracion"
    JUEGO = "juego"
    RECUPERACION = "recuperacion"


class TurnTone(str, enum.Enum):
    """Tono del TURNO en composición: efímero por respuesta, derivado, y
    jamás persistido ni parte de `PresenceState` (v1.2 §1.2).

    Los seis primeros valores son los tipos de turno del addendum §6 que en
    C11.6 quedarán SIN prefijo afectivo por defecto; los cuatro últimos son
    las familias afectivas de la matriz cerrada (celebración ↔ alegría/
    entusiasmo; acompañamiento ↔ ternura/preocupación/recuperación;
    enfoque ↔ concentración; juego ↔ juego). Ante duda: sin copy."""

    INFORMA = "informa"
    CONFIRMA = "confirma"
    ERROR = "error"
    RECHAZA = "rechaza"
    GUARDA = "guarda"
    CIERRE = "cierre"
    CELEBRA = "celebra"
    ACOMPANA = "acompana"
    ENFOCA = "enfoca"
    JUGUETEA = "juguetea"


class PresenceOrigin(str, enum.Enum):
    """Qué produjo el estado actual. Cerrado: JAMÁS texto libre — el enum
    existe precisamente para impedir un campo `razon` (v1.2 §4)."""

    INICIAL = "inicial"
    SENAL_DE_MAX = "senal_de_max"
    ACCION_CONFIRMADA = "accion_confirmada"
    RESOLUCION = "resolucion"
    REINICIO = "reinicio"
    DECAIMIENTO = "decaimiento"
    EXPIRACION = "expiracion"
    TOPE_DE_MODO = "tope_de_modo"


class PresenceSignal(str, enum.Enum):
    """Intención semántica CERRADA que puede mover la presencia (v1.2 §3.1
    + addendum §3). Sin texto del usuario: el léxico (C11.2) traduce a esto."""

    LOGRO = "logro"                        # expresión explícita → entusiasmo
    CANSANCIO = "cansancio"                # expresión explícita → ternura
    FRUSTRACION = "frustracion"            # frustración/estrés/agobio → preocupación
    PETICION_DE_JUEGO = "peticion_de_juego"
    PETICION_DE_ENFOQUE = "peticion_de_enfoque"    # addendum §3
    PETICION_DE_PAUSA = "peticion_de_pausa"        # addendum §3 → recuperación
    ACCION_CONFIRMADA = "accion_confirmada"        # primer plano recién confirmado
    RESOLUCION = "resolucion"              # «ya se resolvió» → calma/0 inmediato
    BAJADA_SOLICITADA = "bajada_solicitada"  # «no estoy de humor» → calma/0
    REINICIO = "reinicio"                  # intent explícito → calma/0


class Expresion(str, enum.Enum):
    """Expresión facial derivada por modo (Anexo A). Para el futuro avatar."""

    NEUTRAL_SERENA = "neutral_serena"
    SONRISA_LEVE = "sonrisa_leve"
    SONRISA_AMPLIA = "sonrisa_amplia"
    MIRADA_SUAVE = "mirada_suave"
    CENO_SUAVE = "ceno_suave"
    MIRADA_ATENTA = "mirada_atenta"
    BRILLO_TRAVIESO = "brillo_travieso"
    PARPADOS_SUAVES = "parpados_suaves"


class Prosodia(str, enum.Enum):
    """Estilo prosódico derivado por modo (Anexo A). Para la futura voz."""

    NEUTRA_CALIDA = "neutra_calida"
    CALIDA = "calida"
    ANIMADA = "animada"
    SUAVE_LENTA = "suave_lenta"
    PAUSADA_BAJA = "pausada_baja"
    ENFOCADA = "enfocada"
    LIGERA = "ligera"
    TRANQUILA_BAJA = "tranquila_baja"


class PresenceCopyKey(str, enum.Enum):
    """CLAVE de copy — el DTO jamás transporta frases (addendum §6). La
    tabla de frases exactas llega en C11.6; `REINICIO_OK` responde al
    intent de reinicio y no deriva de un modo."""

    CALMA = "calma"
    ALEGRIA_SUAVE = "alegria_suave"
    ENTUSIASMO = "entusiasmo"
    TERNURA = "ternura"
    PREOCUPACION = "preocupacion"
    CONCENTRACION = "concentracion"
    JUEGO = "juego"
    RECUPERACION = "recuperacion"
    REINICIO_OK = "reinicio_ok"


class PresenceState(BaseModel):
    """Estado narrativo del personaje. Frozen: ninguna excepción puede
    dejarlo parcialmente mutado — las transiciones construyen SIEMPRE un
    objeto nuevo y el commit es un intercambio de referencia (Anexo E.2).

    `desde` es la entrada al MODO actual (gobierna permanencia y el tope de
    preocupación). `ultimo_impulso` es el ancla del decaimiento — el
    `ultimo_checkpoint` del contrato (v1.2 §2.3): se refresca con cada
    señal que fija o refuerza la intensidad y avanza en pasos exactos de
    `DECAIMIENTO_S` al decaer. `ultima_actividad` es el último turno
    aceptado (gobierna la expiración por inactividad)."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    modo: PresenceMode
    intensidad: int = Field(ge=INTENSIDAD_MIN, le=INTENSIDAD_MAX)
    desde: datetime
    ultimo_impulso: datetime
    ultima_actividad: datetime
    origen: PresenceOrigin

    @field_validator("desde", "ultimo_impulso", "ultima_actividad")
    @classmethod
    def _aware_y_utc(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError(
                "los instantes de presencia deben tener zona horaria"
            )
        return value.astimezone(timezone.utc)

    @model_validator(mode="after")
    def _solo_estados_canonicos(self) -> "PresenceState":
        """Un `PresenceState` fuera de los 22 estados canónicos NO puede
        existir (auditoría C11.1): `calma` exige intensidad 0 y cualquier
        modo no-calma exige 1..3. Los pares brutos se colapsan con
        `canonicalizar`, nunca construyendo estados inválidos."""
        if self.modo is PresenceMode.CALMA:
            if self.intensidad != 0:
                raise ValueError("calma solo existe con intensidad 0")
        elif self.intensidad == 0:
            raise ValueError(
                "un modo no-calma exige intensidad 1..3; el cero canónico "
                "es calma/0 (usa canonicalizar)"
            )
        return self

    def __repr__(self) -> str:  # sin origen ni timestamps (v1.2 §4.5)
        return (
            f"PresenceState(modo={self.modo.value!r}, "
            f"intensidad={self.intensidad})"
        )

    def __str__(self) -> str:
        return self.__repr__()
