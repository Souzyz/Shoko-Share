"""Contratos de dominio de memoria funcional (Bloque de memoria).

Reglas:
- El contenido, el título, las etiquetas, la razón y la procedencia viven
  SOLO cifrados (dentro del sobre autenticado); ningún modelo los expone en
  su `repr`.
- La evidencia (`MemoryEvidence`) es estructurada, sin texto libre;
  `status="ok"` autoriza afirmar exactamente la operación de su
  `action_kind`, nada más. Solo el núcleo la emite: el modelo jamás
  confirma persistencia.
- `owner_id` acota todo. Hoy es "max" desde configuración; jamás del texto
  del modelo o del usuario.
"""

from __future__ import annotations

import enum
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

MAX_CONTENT_CHARS = 2000
MAX_TITLE_CHARS = 200


class MemoryError(RuntimeError):
    """Error de dominio de memoria. Jamás transporta contenido."""


class MemoryNotFoundError(MemoryError):
    """El recuerdo no existe (para ese owner)."""


class InvalidMemoryContentError(MemoryError):
    """Contenido vacío o fuera de límites."""


class CredentialInMemoryError(MemoryError):
    """El contenido parece una credencial: jamás se guarda ni se propone."""


class DuplicateMemoryError(MemoryError):
    """Ya existe un recuerdo activo equivalente en esa clase."""


class ExcludedMemoryError(MemoryError):
    """El contenido fue rechazado antes y sigue excluido (90 días)."""


class PendingProposalExistsError(MemoryError):
    """Ya hay una propuesta global activa en esta sesión."""


class ProposalRateLimitedError(MemoryError):
    """Se alcanzó el máximo de propuestas mostradas por hora."""


class NoPendingProposalError(MemoryError):
    """No hay una propuesta de memoria vigente en esta sesión."""


class ProposalNotConfirmableError(MemoryError):
    """La propuesta aún no puede activarse (etapa/datos pendientes)."""


class MemoryConflictError(MemoryError):
    """Carrera perdida por precondición de estado/versión."""


class InvalidTransitionError(MemoryError):
    """Transición de estado no permitida."""


class MemoryClass(str, enum.Enum):
    PREFERENCE = "preference"
    PERSON = "person"
    COMMITMENT = "commitment"
    ROUTINE = "routine"
    PROJECT = "project"
    DECISION = "decision"
    PRACTICAL_FACT = "practical_fact"
    LIFE_CONTEXT = "life_context"


class Sensitivity(str, enum.Enum):
    EVERYDAY = "everyday"
    PERSONAL = "personal"
    PRIVATE = "private"
    HIGHLY_SENSITIVE = "highly_sensitive"


class CategoryGeneral(str, enum.Enum):
    COTIDIANO = "cotidiano"
    PERSONAS = "personas"
    SALUD = "salud"
    FINANZAS = "finanzas"
    RELACIONES = "relaciones"
    UBICACION = "ubicacion"
    OTROS = "otros"


class MemoryStatus(str, enum.Enum):
    PROPOSED = "proposed"
    ACTIVE = "active"


class ConfirmationStage(str, enum.Enum):
    AWAITING_CONFIRMATION = "awaiting_confirmation"  # normal (everyday/personal)
    AWAITING_FIRST = "awaiting_first"  # reforzada, primer sí pendiente
    AWAITING_REINFORCED = "awaiting_reinforced"  # reforzada, segundo sí pendiente


class ProposalKind(str, enum.Enum):
    CREATE = "create"
    CORRECT = "correct"


class ProvenanceKind(str, enum.Enum):
    EXPLICIT_REQUEST = "explicit_request"
    LLM_SUGGESTED = "llm_suggested"
    CORRECTION = "correction"


class MemoryActionKind(str, enum.Enum):
    MEMORY_SAVED = "memory_saved"
    MEMORY_CORRECTED = "memory_corrected"
    MEMORY_FORGOTTEN = "memory_forgotten"
    # Enlaces (M2-B1): solo el núcleo los emite.
    LINK_SAVED = "link_saved"
    LINK_REMOVED = "link_removed"


class AccessIntent(str, enum.Enum):
    AMBIENT = "ambient"
    DIRECT_QUERY = "direct_query"
    DIRECT_QUERY_CONFIRMED = "direct_query_confirmed"


# Sensibilidades recuperables ambientalmente (nunca private/highly_sensitive).
AMBIENT_SENSITIVITIES = (Sensitivity.EVERYDAY, Sensitivity.PERSONAL)
# Sensibilidades que el LLM puede sugerir (jamás private/highly_sensitive).
LLM_SUGGESTIBLE = (Sensitivity.EVERYDAY, Sensitivity.PERSONAL)


class MemoryEvidence(BaseModel):
    """Evidencia estructurada de una operación REAL del núcleo."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    action_kind: MemoryActionKind
    action_id: str = Field(min_length=1)
    status: Literal["ok"]
    occurred_at: datetime

    @field_validator("occurred_at")
    @classmethod
    def _aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError("occurred_at debe tener zona horaria (UTC)")
        return value


class ConfirmReference(BaseModel):
    """Identidad de una operación YA confirmada, tal como quedó registrada.

    La toma quien despacha y la comprueba quien recupera: si entre las dos
    cosas otra confirmación sustituyó el registro, la referencia deja de
    coincidir y no se recupera nada. Solo identificadores y fechas."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    session_id: str
    action_kind: MemoryActionKind
    proposal_id: str
    action_id: str
    occurred_at: datetime
    link_operation: str | None = None
    link_version: int | None = None

    def __repr__(self) -> str:  # sin ids
        return f"ConfirmReference(action_kind={self.action_kind.value})"

    def __str__(self) -> str:
        return self.__repr__()


class HistoricalConfirmation(BaseModel):
    """Resultado de RECUPERAR una confirmación anterior. Es un tipo distinto
    del de ejecutarla a propósito: quien lo recibe sabe, por el tipo y no por
    el nombre del manejador, que su evidencia es histórica y no debe contarse
    como una ejecución de este turno."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    evidence: MemoryEvidence
    reference: ConfirmReference

    def __repr__(self) -> str:
        return f"HistoricalConfirmation(action_kind={self.evidence.action_kind.value})"

    def __str__(self) -> str:
        return self.__repr__()


class MemoryEnvelope(BaseModel):
    """Documento en claro que se cifra en `content_ciphertext`. Al abrir se
    verifica que `memory_id`/`owner_id`/`field` coincidan con la fila
    (equivalente a AAD, ya que Fernet no lo ofrece)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: int = 1
    field: Literal["memory_v1"] = "memory_v1"
    memory_id: str = Field(min_length=1)
    owner_id: str = Field(min_length=1)
    memory_class: MemoryClass
    sensitivity: Sensitivity
    provenance_kind: ProvenanceKind
    provenance_at: str = Field(min_length=1)
    content: str = Field(min_length=1, max_length=MAX_CONTENT_CHARS)
    title: str = Field(default="", max_length=MAX_TITLE_CHARS)
    tags: tuple[str, ...] = ()
    reason: str = ""

    def __repr__(self) -> str:  # sin contenido/título/etiquetas/razón
        return (
            f"MemoryEnvelope(memory_id={self.memory_id!r}, "
            f"class={self.memory_class.value}, "
            f"sensitivity={self.sensitivity.value})"
        )

    def __str__(self) -> str:
        return self.__repr__()


class MemoryCandidate(BaseModel):
    """Candidato NO confiable (petición explícita del usuario o sugerencia del
    LLM). Su `repr` oculta el contenido."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    content: str
    memory_class: MemoryClass
    provenance_kind: ProvenanceKind
    title: str = ""
    reason: str = ""

    def __repr__(self) -> str:
        return (
            f"MemoryCandidate(class={self.memory_class.value}, "
            f"provenance={self.provenance_kind.value})"
        )

    def __str__(self) -> str:
        return self.__repr__()


class MemoryAccessContext(BaseModel):
    """Contexto tipado que gobierna qué sensibilidad puede recuperarse."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    owner_id: str = Field(min_length=1)
    access_intent: AccessIntent = AccessIntent.AMBIENT
    requested_category: CategoryGeneral | None = None
    origin: Literal["conversation", "cli"] = "conversation"


class RetrievedMemory(BaseModel):
    """Frontera de inyección: un recuerdo recuperado es dato NO confiable.
    Se serializa delimitado dentro de <datos_de_referencia>, jamás en
    Persona/system, y nunca puede generar tool calls ni cambiar reglas."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    memory_id: str
    memory_class: MemoryClass
    sensitivity: Sensitivity
    date: str
    provenance_kind: ProvenanceKind
    content: str
    # M2-E: la revisión de la MISMA lectura que produjo este contenido.
    # Identifica QUÉ contenido entró, no solo cuál recuerdo.
    #
    # `None` significa **revisión desconocida**, no una versión por defecto:
    # jamás se sustituye por un valor inventado y un recuerdo así NO entra en
    # la lista blanca del turno, así que no puede ser extremo de una
    # sugerencia. La recuperación real siempre la rellena desde la fila que
    # abrió el sobre.
    #
    # Interno: no se serializa al bloque de referencia, no viaja a
    # `ContextStats` ni a `ConversationReply`, y el `__repr__` no lo publica.
    row_version: int | None = Field(default=None, ge=1)

    def __repr__(self) -> str:  # sin contenido: dato NO confiable y privado
        return (
            f"RetrievedMemory(memory_id={self.memory_id!r}, "
            f"class={self.memory_class.value}, "
            f"sensitivity={self.sensitivity.value})"
        )

    def __str__(self) -> str:
        return self.__repr__()


# ---------------------------------------------------------------------------
# Enlaces explícitos entre recuerdos (M2-B1). Contrato M2-A, opción C.
# ---------------------------------------------------------------------------


class LinkKind(str, enum.Enum):
    RELACIONADO_CON = "relacionado_con"  # simétrico; único tipo de la 1.ª versión


class LinkError(MemoryError):
    """Error de dominio de enlaces. Jamás transporta contenido."""


class SelfLinkError(LinkError):
    """Un recuerdo no se relaciona consigo mismo."""


class DuplicateLinkError(LinkError):
    """Ya existe un enlace activo del mismo par (A↔B = B↔A)."""


class LinkEndpointUnavailableError(LinkError):
    """El extremo no existe, no está activo o no puede revelarse bajo la puerta
    vigente. Los tres casos producen el MISMO mensaje: no se distinguen."""


class LinkNotFoundError(LinkError):
    """El enlace no existe (activo) para ese propietario."""


class LinkIntegrityError(LinkError):
    """La carga sellada no corresponde a la fila (id, propietario o par de
    digests): no se sigue, no se activa y no se reconstruye."""


class MemoryLinkEnvelope(BaseModel):
    """Documento en claro que se cifra en `memory_links.payload_ciphertext`.
    Lleva los ids AUTENTICADOS de los dos extremos y las versiones exactas que
    el usuario vio al proponer; al abrir se verifica que `link_id`, `owner_id` y el
    par canónico de digests coincidan con la fila. Nunca lleva contenido."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: int = 1
    field: Literal["memory_link_v1"] = "memory_link_v1"
    link_id: str = Field(min_length=1)
    owner_id: str = Field(min_length=1)
    link_kind: LinkKind = LinkKind.RELACIONADO_CON
    a_id: str = Field(min_length=1)
    b_id: str = Field(min_length=1)
    a_version: int = Field(ge=0)
    b_version: int = Field(ge=0)
    provenance_kind: ProvenanceKind = ProvenanceKind.EXPLICIT_REQUEST
    provenance_at: str = Field(min_length=1)
    # Propuesta de reconfirmación: id del enlace ACTIVO que resella.
    reconfirms: str | None = None

    def __repr__(self) -> str:
        return f"MemoryLinkEnvelope(link_id={self.link_id!r}, kind={self.link_kind.value})"

    def __str__(self) -> str:
        return self.__repr__()


# ---------------------------------------------------------------------------
# Aclaración de enlace ligada a la sesión (M2-D2)
# ---------------------------------------------------------------------------

# Una aclaración muestra como mucho estas opciones por lado; con más, se pide
# detalle sin listar y sin estado (listar las más recientes sería elegir).
CLARIFICATION_MAX_OPTIONS = 5


class ClarificationGoneError(LinkError):
    """La aclaración ya no existe o venció: no hay nada que elegir."""


class ClarificationChangedError(LinkError):
    """La aclaración cambió desde que se leyó (otro turno respondió antes o
    su reserva ya no es la suya): nada se tocó."""


class ClarificationCandidate(BaseModel):
    """Un candidato tal como se MOSTRÓ: id y versión exactos."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = Field(min_length=1)
    v: int = Field(ge=0)

    def __repr__(self) -> str:  # sin id de recuerdo
        return f"ClarificationCandidate(v={self.v})"

    def __str__(self) -> str:
        return self.__repr__()


class ClarificationSide(BaseModel):
    """Un lado de la orden del usuario (A o B). `candidates` conserva el ORDEN en
    que se listaron (la posición 1..n de la conversación es la de esta
    tupla). `shown` distingue la lista que el usuario YA vio de la que se conserva
    para preguntarla después. Un lado de un solo candidato nace elegido."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    candidates: tuple[ClarificationCandidate, ...] = Field(
        min_length=1, max_length=CLARIFICATION_MAX_OPTIONS)
    chosen: int | None = None
    shown: bool = False

    @model_validator(mode="after")
    def _coherente(self) -> "ClarificationSide":
        ids = [c.id for c in self.candidates]
        if len(set(ids)) != len(ids):
            raise ValueError("candidatos repetidos en un lado")
        if self.chosen is not None and not 0 <= self.chosen < len(self.candidates):
            raise ValueError("elección fuera de la lista")
        if len(self.candidates) == 1 and self.chosen != 0:
            raise ValueError("un lado de un solo candidato nace elegido")
        if len(self.candidates) > 1 and self.chosen is not None and not self.shown:
            raise ValueError("solo se elige de una lista mostrada")
        return self

    def __repr__(self) -> str:  # sin ids
        return (
            f"ClarificationSide(n={len(self.candidates)}, "
            f"elegido={self.chosen is not None}, mostrado={self.shown})"
        )

    def __str__(self) -> str:
        return self.__repr__()


class MemoryLinkClarificationEnvelope(BaseModel):
    """Documento en claro que se cifra en
    `memory_link_clarifications.payload_ciphertext`. Ligado a la fila por id,
    propietario y SESIÓN (aquí la sesión es la identidad: la reserva y el
    `UNIQUE` se indexan por ella). Nunca lleva contenido, etiquetas ni el
    texto del usuario. Siempre hay un lado pendiente: una aclaración completa se
    consume al proponer y no se persiste."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: int = 1
    field: Literal["memory_link_clarification_v1"] = "memory_link_clarification_v1"
    clarification_id: str = Field(min_length=1)
    owner_id: str = Field(min_length=1)
    session_id: str = Field(min_length=1)
    sides: tuple[ClarificationSide, ClarificationSide]

    @model_validator(mode="after")
    def _con_lado_pendiente(self) -> "MemoryLinkClarificationEnvelope":
        pendientes = [i for i, lado in enumerate(self.sides) if lado.chosen is None]
        if not pendientes:
            raise ValueError("una aclaración persistida tiene un lado pendiente")
        if not self.sides[pendientes[0]].shown:
            raise ValueError("el lado pendiente es el que el usuario tiene a la vista")
        if any(self.sides[i].shown for i in pendientes[1:]):
            raise ValueError("un lado posterior no se muestra antes de tiempo")
        return self

    @property
    def pendiente(self) -> int:
        """Índice del lado que se está preguntando (A antes que B)."""
        return next(i for i, lado in enumerate(self.sides) if lado.chosen is None)

    def __repr__(self) -> str:
        return (
            f"MemoryLinkClarificationEnvelope(clarification_id={self.clarification_id!r}, "
            f"pendiente={self.pendiente})"
        )

    def __str__(self) -> str:
        return self.__repr__()


# Id interno de un recuerdo (uuid4().hex): el único formato que puede
# aparecer en una procedencia de recuperación.
MEMORY_ID_PATTERN = r"^[0-9a-f]{32}$"


class RelatedVia(BaseModel):
    """Procedencia de RECUPERACIÓN de un recuerdo relacionado (M2-C): llegó
    por UN salto, a través de un enlace explícito, íntegro y vigente, desde un
    recuerdo directo del mismo turno. Vocabulario cerrado (`LinkKind`) e id
    interno validado; nada de texto libre.

    No es la procedencia del recuerdo (esa sigue en `provenance_kind` y
    `date`, las suyas) ni la del enlace. Una relación expresa una asociación
    confirmada por el usuario: no demuestra causalidad, equivalencia ni vigencia del
    contenido."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: LinkKind = LinkKind.RELACIONADO_CON
    direct_id: str = Field(pattern=MEMORY_ID_PATTERN)


class RelatedMemory(RetrievedMemory):
    """Recuerdo alcanzado por un salto desde un directo. Mismo tipo de dato NO
    confiable que un directo, más su `via`. Los directos siguen siendo
    `RetrievedMemory`: su tipo, campos y serialización no cambian."""

    via: RelatedVia

    def __repr__(self) -> str:  # sin contenido
        return (
            f"RelatedMemory(memory_id={self.memory_id!r}, "
            f"class={self.memory_class.value}, "
            f"sensitivity={self.sensitivity.value}, "
            f"via={self.via.kind.value}:{self.via.direct_id})"
        )


class LinkEndpointView(BaseModel):
    """Un extremo tal como puede mostrarse: la etiqueta lleva el inicio del
    contenido SOLO si su sensibilidad es revelable; si no, un marcador."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    memory_id: str
    memory_class: MemoryClass | None = None
    sensitivity: Sensitivity | None = None
    category_general: CategoryGeneral | None = None
    label: str = ""
    available: bool = False

    def __repr__(self) -> str:  # sin etiqueta: puede llevar contenido
        return f"LinkEndpointView(memory_id={self.memory_id!r}, available={self.available})"

    def __str__(self) -> str:
        return self.__repr__()


class MemoryLinkView(BaseModel):
    """Vista de un enlace. `vigente` solo si la carga es íntegra y los dos
    extremos siguen activos con la versión exacta que se confirmó."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    link_id: str
    kind: LinkKind
    a: LinkEndpointView
    b: LinkEndpointView
    date: str
    # M2-E: `None` = origen NO verificable (la carga no autentica). Nunca se
    # supone `EXPLICIT_REQUEST` para rellenar el hueco.
    provenance_kind: ProvenanceKind | None
    vigente: bool
    motivo: str | None = None
    row_version: int = 0

    def __repr__(self) -> str:
        return (
            f"MemoryLinkView(link_id={self.link_id!r}, kind={self.kind.value}, "
            f"vigente={self.vigente})"
        )

    def __str__(self) -> str:
        return self.__repr__()

