"""Enlaces explícitos `relacionado_con` entre recuerdos (M2-B1).

Contrato M2-A, opción C aprobada por el usuario: un registro por enlace con los dos
extremos como digests keyed (dominio `link_endpoint`) en columnas indexadas y
todo lo demás sellado. Reglas que aquí se cumplen:

- **Dos autorizaciones separadas.** Revelar cada extremo (puerta sobre las
  columnas en claro, ANTES de descifrar nada; 1.ª versión: solo `everyday` y
  `personal`) y crear la relación (confirmación explícita).
- **Un extremo inexistente y uno no revelable son indistinguibles**: misma
  excepción, mismo texto, cero descifrados.
- **Vista previa válida antes de dejar una propuesta confirmable**: los dos
  sobres se abren antes de insertar; si uno no abre, no queda nada.
- **Versiones exactas** de los dos extremos, selladas en la carga. Confirmar
  rechaza expiradas, extremos cambiados o desaparecidos, sin efectos parciales.
- **Un enlace cuyo extremo cambió no es vigente**: se lista como
  desactualizado y reconfirmarlo exige una nueva revisión de los dos extremos.
- **Relacionar no modifica contenido ni procedencia** de ningún recuerdo.
- Reservas globales, TTL, rate-limit y evidencia: los del núcleo. El modelo
  jamás confirma un enlace ni tiene herramientas de enlaces. La conversación
  llega aquí solo por una petición explícita del usuario ya resuelta a dos ids
  (M2-D1, `MemoryCapability`); la CLI, con identificadores.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import TypeVar

from asuna.core.memory.envelope import MemoryEnvelopeCrypto
from asuna.core.memory.models import (
    AMBIENT_SENSITIVITIES,
    CategoryGeneral,
    ClarificationCandidate,
    ClarificationChangedError,
    ClarificationGoneError,
    ClarificationSide,
    DuplicateLinkError,
    LinkEndpointUnavailableError,
    LinkEndpointView,
    LinkIntegrityError,
    LinkKind,
    LinkNotFoundError,
    MemoryActionKind,
    MemoryClass,
    MemoryConflictError,
    MemoryEvidence,
    MemoryLinkClarificationEnvelope,
    MemoryLinkEnvelope,
    MemoryLinkView,
    PendingProposalExistsError,
    ProposalRateLimitedError,
    ProvenanceKind,
    SelfLinkError,
    Sensitivity,
)
from asuna.core.memory.link_payload import (
    ClarificationPayloadVerifier,
    LinkPayloadVerifier,
    link_endpoint_digest,  # noqa: F401 - reexportado (service.py y pruebas)
    motivo_de_vigencia,
)
from asuna.security.crypto import FieldCrypto
from asuna.security.keyed_digest import KeyedDigest
from asuna.storage.db import transaction
from asuna.storage.repos.memories import MemoriesRepo, MemoryRow
from asuna.storage.repos.memory_confirm_ledger import delete_confirm_ledger_on_conn
from asuna.storage.repos.memory_link_clarifications import (
    ClarificationRow,
    MemoryLinkClarificationsRepo,
    check_clarification_candidates_on_conn,
    consume_clarification_on_conn,
    insert_clarification_on_conn,
    purge_expired_clarifications_on_conn,
)
from asuna.storage.repos.memory_links import (
    LinkKeyset,
    MemoryLinkRow,
    MemoryLinksRepo,
    check_proposal_endpoints_on_conn,
    check_reconfirm_target_on_conn,
    delete_expired_link_proposals_on_conn,
    insert_link_proposal_on_conn,
)
from asuna.storage.repos.proposal_reservations import ProposalReservationsRepo
from asuna.storage.repos.proposal_shown_events import (
    count_shown_last_hour,
    insert_shown_event,
)

logger = logging.getLogger(__name__)

T = TypeVar("T")

# P2 (decisión del usuario): la 1.ª versión solo relaciona everyday y personal.
LINKABLE_SENSITIVITIES: tuple[Sensitivity, ...] = tuple(AMBIENT_SENSITIVITIES)
# Un solo mensaje para «no existe», «no está activo» y «no puede revelarse».
ENDPOINT_UNAVAILABLE_MESSAGE = "No encuentro un recuerdo que pueda usar para eso."
ENDPOINT_CHANGED_MESSAGE = (
    "Uno de los recuerdos cambió mientras preparaba la propuesta; no propuse "
    "nada. Vuelve a intentarlo para revisarlo."
)
PREVIEW_CHARS = 80


@dataclass(frozen=True)
class LinkProposalOutcome:
    link_id: str
    a_id: str
    b_id: str
    preview_lines: tuple[str, ...]
    reconfirms: str | None = None
    # Contenido de A y B tal como se validó para la vista previa (M2-D: la
    # conversación lo presenta sin ids ni etiquetas técnicas). Nunca en repr.
    contents: tuple[str, ...] = ()

    def __repr__(self) -> str:  # la vista previa lleva contenido
        return f"LinkProposalOutcome(link_id={self.link_id!r}, reconfirms={self.reconfirms!r})"

    def __str__(self) -> str:
        return self.__repr__()


@dataclass
class LinkConfirmResult:
    """Resultado de confirmar. `kind` dice lo que HIZO la operación;
    `estado_posterior` dice cómo quedó el enlace al terminar ('vigente',
    'desactualizado' o 'retirado' si ya no existe; p. ej., un olvido
    justo después).
    La evidencia sale de la operación realizada, no de releer la fila:
    con 'retirado' hay evidencia y `link_id`, pero no vista."""

    kind: str
    evidence: MemoryEvidence | None = None
    view: MemoryLinkView | None = None
    link_id: str | None = None
    estado_posterior: str | None = None
    # Id de la propuesta que ESTE turno intentó confirmar, si llegó a leerla.
    # Con él, quien pierde una carrera puede exigir que el registro sea el de
    # SU propuesta antes de recordarla: un registro antiguo de otra operación
    # no puede enmascarar un `expired` o un `endpoint_changed` reales.
    attempted_proposal_id: str | None = None


@dataclass(frozen=True)
class LinkPage:
    views: tuple[MemoryLinkView, ...]
    next: LinkKeyset | None


# --- Aclaración de enlace ligada a la sesión (M2-D2) ----------------------------


@dataclass(frozen=True)
class ClarificationState:
    """La aclaración de una sesión tal como se LEYÓ: la identidad (id +
    `row_version` + carga) que exige cualquier elección, cancelación o
    consumo posterior. `envelope` es None si la carga no se pudo verificar.
    `vigente` = no venció al leerla."""

    clarification_id: str
    row_version: int
    payload: bytes
    expires_at: datetime
    envelope: MemoryLinkClarificationEnvelope | None
    vigente: bool

    def __repr__(self) -> str:  # sin carga ni ids de recuerdos
        return (
            f"ClarificationState(row_version={self.row_version}, vigente={self.vigente}, "
            f"verificable={self.envelope is not None})"
        )

    def __str__(self) -> str:
        return self.__repr__()


@dataclass(frozen=True)
class ClarificationChoice:
    """Resultado de elegir un candidato del lado pendiente.

    - 'advanced': quedaba otro lado; se persistió (`state` nuevo) y ese lado
      pasa a estar a la vista.
    - 'complete': los dos lados quedan con un candidato. NO se persiste: lo
      consume la propuesta (`consumption`), que lo vuelve a comprobar todo en
      su propia transacción.
    - 'gone' | 'changed' | 'candidate_unavailable' | 'candidate_changed':
      nada cambió."""

    kind: str
    state: ClarificationState | None = None
    consumption: "ClarificationConsumption | None" = None

    def __repr__(self) -> str:
        return f"ClarificationChoice(kind={self.kind!r})"

    def __str__(self) -> str:
        return self.__repr__()


@dataclass(frozen=True)
class ClarificationConsumption:
    """Lo que la propuesta consume: la aclaración tal como se leyó, los dos
    extremos elegidos con las versiones que el usuario vio y la lista entera del
    último lado elegido, que debe seguir vigente."""

    state: ClarificationState
    a: tuple[str, int]
    b: tuple[str, int]
    required: tuple[tuple[str, int], ...]

    def __repr__(self) -> str:
        return f"ClarificationConsumption(row_version={self.state.row_version})"

    def __str__(self) -> str:
        return self.__repr__()


def _elegido_de(lado: ClarificationSide) -> tuple[str, int]:
    if lado.chosen is None:
        raise ValueError("un lado sin elegir no se consume")
    candidato = lado.candidates[lado.chosen]
    return candidato.id, candidato.v


_CONSUMO_ERRORES: dict[str, Callable[[], Exception]] = {
    "gone": lambda: ClarificationGoneError("Esa lista ya no está pendiente."),
    "changed": lambda: ClarificationChangedError("Esa lista cambió; no elegí nada."),
    "reservation_conflict": lambda: ClarificationChangedError("Esa lista cambió; no elegí nada."),
    "candidate_unavailable": lambda: LinkEndpointUnavailableError(ENDPOINT_UNAVAILABLE_MESSAGE),
    "candidate_changed": lambda: MemoryConflictError(ENDPOINT_CHANGED_MESSAGE),
}


async def sin_abandonar(trabajo: Awaitable[T]) -> T:
    """Lleva `trabajo` hasta el final aunque cancelen al llamador y propaga
    la cancelación DESPUÉS. Mismo patrón que `core/memory/restore.py`: el
    `shield` protege la tarea, el bucle absorbe cancelaciones repetidas sin
    dejarla huérfana y el resultado se recoge siempre.

    No es un `shield` a secas: quien llama NO sigue mientras el trabajo corre
    por detrás. Termina cuando la tarea termina, así que solo acota lo que ya
    esté acotado (aquí, una transacción de SQLite con su `busy_timeout`).

    Si hubo cancelación, gana la cancelación: es lo que pidió el llamador y
    es lo que salía antes de este ayudante. Un fallo del trabajo no se oculta
    —se registra y viaja encadenado como causa—, pero no sustituye a la
    `CancelledError`; si no hubo cancelación, el fallo se propaga tal cual.

    CONTRATO: el trabajo NO puede esperar un candado que retenga quien llama.
    Aquí la tarea externa sostiene la puerta del silencio mientras espera a la
    interna: si la interna intentase tomar esa misma puerta, se bloquearían la
    una a la otra. Por eso `silenciar_bajo_puerta` no toca el candado."""
    tarea = asyncio.ensure_future(trabajo)
    cancelada: asyncio.CancelledError | None = None
    while not tarea.done():
        try:
            await asyncio.shield(tarea)
        except asyncio.CancelledError as exc:
            if tarea.cancelled():
                raise            # la cancelación viene del propio trabajo
            cancelada = exc      # nos cancelaron a nosotros: seguimos esperando
        except BaseException:    # noqa: BLE001 - el desenlace se lee del `tarea`
            pass                 # el trabajo falló; se trata al salir del bucle
    if cancelada is None:
        return tarea.result()
    fallo = None if tarea.cancelled() else tarea.exception()
    if fallo is not None:
        logger.error(
            "Trabajo inabandonable: terminó con %s y el llamador ya estaba "
            "cancelado.", type(fallo).__name__)
        raise cancelada from fallo
    raise cancelada


class MemoryLinkService:
    def __init__(
        self,
        links: MemoryLinksRepo,
        memories: MemoriesRepo,
        reservations: ProposalReservationsRepo,
        crypto: FieldCrypto,
        digest: KeyedDigest,
        *,
        owner_id: str,
        proposal_ttl_minutes: int = 10,
        max_proposals_per_hour: int = 2,
        clock: Callable[[], datetime] | None = None,
        clarifications: MemoryLinkClarificationsRepo | None = None,
    ) -> None:
        self._links = links
        self._memories = memories
        self._reservations = reservations
        self._crypto = crypto
        self._envelope = MemoryEnvelopeCrypto(crypto)
        self._digest = digest
        # UNA sola interpretación del sobre de enlace, compartida con la
        # recuperación de un salto (M2-C).
        self._verifier = LinkPayloadVerifier(crypto, digest)
        # M2-D2: aclaraciones de la misma base; con el mismo reloj que las
        # propuestas (crear y consumir usan `self._clock`).
        self._clarifications = (
            clarifications if clarifications is not None
            else MemoryLinkClarificationsRepo(links.db)
        )
        self._clarification_verifier = ClarificationPayloadVerifier(crypto)
        self._owner = owner_id
        self._ttl = timedelta(minutes=proposal_ttl_minutes)
        self._max_per_hour = max_proposals_per_hour
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    # --- digests y carga -------------------------------------------------------

    def endpoint_digest(self, memory_id: str) -> bytes:
        return self._verifier.endpoint_digest(self._owner, memory_id)

    def pair_of(self, a_id: str, b_id: str) -> tuple[bytes, bytes]:
        return self._verifier.pair_of(self._owner, a_id, b_id)

    def seal_payload(self, envelope: MemoryLinkEnvelope) -> bytes:
        return self._verifier.seal(envelope)

    def open_payload(self, row: MemoryLinkRow | sqlite3.Row) -> MemoryLinkEnvelope:
        """Abre la carga y exige que la fila le corresponda: `link_id`,
        propietario y el par canónico recalculado desde los ids AUTENTICADOS.
        Una discordancia no se sigue ni se activa, y no se reconstruye la
        relación desde las columnas. Delegado en `LinkPayloadVerifier`, la
        misma interpretación que usa la recuperación; errores cerrados en
        `LinkIntegrityError`."""
        return self._verifier.open_row(self._owner, row)

    # --- extremos: puertas antes de descifrar ----------------------------------

    async def _endpoint_rows(self, *ids: str) -> dict[str, MemoryRow]:
        """Filas de los extremos, con las puertas sobre columnas en claro.
        Inexistente, no activo o no revelable: la MISMA excepción."""
        filas: dict[str, MemoryRow] = {}
        for memory_id in ids:
            row = await self._memories.get(self._owner, memory_id)
            if (row is None or row.status != "active"
                    or Sensitivity(row.sensitivity) not in LINKABLE_SENSITIVITIES):
                raise LinkEndpointUnavailableError(ENDPOINT_UNAVAILABLE_MESSAGE)
            filas[memory_id] = row
        return filas

    def _content(self, row: MemoryRow) -> str:
        return self._envelope.open(
            row.content_ciphertext, expected_memory_id=row.id, expected_owner=row.owner_id,
            expected_class=MemoryClass(row.class_), expected_sensitivity=Sensitivity(row.sensitivity),
        ).content

    @staticmethod
    def _preview(a_id: str, b_id: str, contents: dict[str, str], *, reconfirm: bool) -> tuple[str, ...]:
        verbo = "Reconfirmar la relación" if reconfirm else "Relacionar"
        return (
            f"{verbo} ({LinkKind.RELACIONADO_CON.value}):",
            f"  A [{a_id[:8]}] {contents[a_id]}",
            f"  B [{b_id[:8]}] {contents[b_id]}",
        )

    async def _reserve_proposal(
        self,
        session_id: str,
        row: MemoryLinkRow,
        now: datetime,
        *,
        endpoints: tuple[tuple[str, int, bytes], ...],
        target: tuple[str, int, bytes, tuple[bytes, bytes]] | None = None,
        consuming: ClarificationConsumption | None = None,
    ) -> None:
        """Reserva e inserta la propuesta en UNA transacción que antes vuelve a
        comprobar, en la misma conexión y sin llamadas asíncronas, lo que
        respalda la vista previa: extremos (propietario, estado, sensibilidad,
        versión y sobre) y, al reconfirmar, el enlace objetivo (versión, carga
        y par). Si un olvido o una corrección ganó antes, la excepción deshace
        la reserva, la propuesta y el evento de propuesta mostrada.

        Con `consuming` (M2-D2) la sesión ya está reservada por la aclaración:
        en lugar de reservar, la MISMA transacción consume la aclaración (fila
        vigente con su versión y carga, la lista del último lado vigente y la
        reserva por token) y re-liga la reserva a la propuesta, extendiendo su
        vencimiento al de la propuesta. Cualquier excepción posterior (límite,
        extremo cambiado) deshace también el consumo: la aclaración y su
        reserva quedan como estaban y quien llama decide si cancelarla."""
        allowed = tuple(s.value for s in LINKABLE_SENSITIVITIES)

        def insert(conn: sqlite3.Connection) -> None:
            if target is not None:
                estado = check_reconfirm_target_on_conn(conn, self._owner, *target)
                if estado == "link_gone":
                    raise LinkNotFoundError("Ese enlace ya no existe.")
                if estado == "link_changed":
                    raise MemoryConflictError(
                        "Ese enlace cambió mientras preparaba la propuesta; no propuse nada.")
                if estado == "target_discordant":
                    raise LinkIntegrityError("El enlace no es íntegro; no propuse nada.")
            fallo = check_proposal_endpoints_on_conn(conn, self._owner, endpoints, allowed)
            if fallo == "endpoint_unavailable":
                raise LinkEndpointUnavailableError(ENDPOINT_UNAVAILABLE_MESSAGE)
            if fallo == "endpoint_changed":
                raise MemoryConflictError(ENDPOINT_CHANGED_MESSAGE)
            if count_shown_last_hour(conn, self._owner, now) >= self._max_per_hour:
                raise ProposalRateLimitedError(
                    "Ya te propuse un par de cosas hace poco; ahorita no te interrumpo más.")
            delete_expired_link_proposals_on_conn(conn, self._owner, session_id, now)
            # M2-D: con una propuesta nueva en la sesión, un «sí» posterior ya
            # no puede reproducir la confirmación de OTRA operación anterior.
            delete_confirm_ledger_on_conn(conn, self._owner, session_id)
            insert_link_proposal_on_conn(conn, row)
            insert_shown_event(conn, self._owner, session_id, now)

        if consuming is None:
            reserved = await self._reservations.reserve(
                self._owner, session_id, "memory", row.id, now, now + self._ttl, insert_fn=insert)
            if not reserved:
                raise PendingProposalExistsError("Ya hay una propuesta pendiente en esta sesión.")
            return
        estado = consuming.state

        def consume(conn: sqlite3.Connection) -> None:
            with transaction(conn, immediate=True):
                resultado = consume_clarification_on_conn(
                    conn, self._owner, session_id, estado.clarification_id, estado.row_version,
                    estado.payload, now, required=consuming.required,
                    allowed_sensitivities=allowed, new_ref=row.id, new_expires_at=now + self._ttl)
                if resultado != "ok":
                    raise _CONSUMO_ERRORES[resultado]()
                insert(conn)

        await self._links.db.run(consume)

    @staticmethod
    def _check_consumed_versions(
        consuming: ClarificationConsumption | None, filas: dict[str, MemoryRow]
    ) -> None:
        """Con una aclaración, la propuesta sella las versiones que el usuario VIO: si
        un extremo cambió desde entonces, nada se propone (antes de descifrar)."""
        if consuming is None:
            return
        esperadas = dict((consuming.a, consuming.b))
        if set(esperadas) != set(filas) or any(
            filas[mid].row_version != version for mid, version in esperadas.items()
        ):
            raise MemoryConflictError(ENDPOINT_CHANGED_MESSAGE)

    # --- proponer ----------------------------------------------------------------

    @staticmethod
    def _check_expected(
        expected: tuple[tuple[str, int], ...] | None, filas: dict[str, MemoryRow]
    ) -> None:
        """M2-E: las referencias que traía el contexto tienen que seguir
        siendo las que se acaban de leer. Sin esto, entre validar la versión y
        leerla aquí cabe una corrección y la propuesta sellaría la versión
        NUEVA: el extremo dejaría de ser el contenido que el usuario vio.

        Exige los DOS extremos: una referencia incompleta no autoriza a
        rellenar el resto con lo que haya. Solo compara; no recaptura."""
        if expected is None:
            return
        esperadas = dict(expected)
        if set(esperadas) != set(filas) or any(
            filas[mid].row_version != version for mid, version in esperadas.items()
        ):
            raise MemoryConflictError(ENDPOINT_CHANGED_MESSAGE)

    async def propose(
        self, session_id: str, a_id: str, b_id: str, *,
        consuming: ClarificationConsumption | None = None,
        expected: tuple[tuple[str, int], ...] | None = None,
        provenance: ProvenanceKind = ProvenanceKind.EXPLICIT_REQUEST,
    ) -> LinkProposalOutcome:
        """`expected` liga la propuesta a las revisiones que traía el contexto
        (M2-E); sin él, la ruta explícita del usuario propone con lo que haya
        cuando lo pide, como siempre. `provenance` la fija el NÚCLEO: nunca
        viaja desde el modelo."""
        now = self._clock()
        if a_id == b_id:
            raise SelfLinkError("Un recuerdo no se relaciona consigo mismo.")
        filas = await self._endpoint_rows(a_id, b_id)
        self._check_expected(expected, filas)
        self._check_consumed_versions(consuming, filas)
        low, high = self.pair_of(a_id, b_id)
        if await self._links.active_pair_exists(self._owner, low, high):
            raise DuplicateLinkError("Esos dos recuerdos ya están relacionados.")
        # Vista previa ANTES de insertar: si un sobre no abre, no queda propuesta.
        contents = {mid: self._content(fila) for mid, fila in filas.items()}
        link_id = uuid.uuid4().hex
        envelope = MemoryLinkEnvelope(
            link_id=link_id, owner_id=self._owner, a_id=a_id, b_id=b_id,
            a_version=filas[a_id].row_version, b_version=filas[b_id].row_version,
            provenance_kind=provenance,
            provenance_at=now.date().isoformat())
        row = MemoryLinkRow(
            id=link_id, owner_id=self._owner, status="proposed", endpoint_low=low,
            endpoint_high=high, payload_ciphertext=self.seal_payload(envelope),
            created_at=now, updated_at=now, expires_at=now + self._ttl,
            session_id=session_id, row_version=0)
        await self._reserve_proposal(
            session_id, row, now,
            endpoints=tuple((mid, f.row_version, f.content_ciphertext) for mid, f in filas.items()),
            consuming=consuming)
        return LinkProposalOutcome(
            link_id, a_id, b_id, self._preview(a_id, b_id, contents, reconfirm=False),
            contents=(contents[a_id], contents[b_id]))

    async def propose_reconfirmation(
        self, session_id: str, link_id: str, *,
        consuming: ClarificationConsumption | None = None,
    ) -> LinkProposalOutcome:
        """Revisión explícita de los DOS extremos de un enlace desactualizado:
        una propuesta nueva con las versiones vigentes, que al confirmarse
        resella el enlace. Las puertas se aplican otra vez a los dos extremos."""
        now = self._clock()
        target = await self._links.get(self._owner, link_id)
        if target is None or target.status != "active":
            raise LinkNotFoundError("Ese enlace no existe.")
        actual = self.open_payload(target)
        filas = await self._endpoint_rows(actual.a_id, actual.b_id)
        self._check_consumed_versions(consuming, filas)
        contents = {mid: self._content(fila) for mid, fila in filas.items()}
        proposal_id = uuid.uuid4().hex
        envelope = MemoryLinkEnvelope(
            link_id=proposal_id, owner_id=self._owner, a_id=actual.a_id, b_id=actual.b_id,
            a_version=filas[actual.a_id].row_version, b_version=filas[actual.b_id].row_version,
            # M2-E: la procedencia dice quién INICIÓ la relación, no quién la
            # revisa. Reconfirmar CONSERVA la del sobre actual; antes la
            # reescribía a `EXPLICIT_REQUEST` y borraba que la había iniciado
            # el modelo.
            provenance_kind=actual.provenance_kind,
            provenance_at=now.date().isoformat(), reconfirms=link_id)
        row = MemoryLinkRow(
            id=proposal_id, owner_id=self._owner, status="proposed",
            endpoint_low=target.endpoint_low, endpoint_high=target.endpoint_high,
            payload_ciphertext=self.seal_payload(envelope), created_at=now, updated_at=now,
            expires_at=now + self._ttl, session_id=session_id, row_version=0)
        await self._reserve_proposal(
            session_id, row, now,
            endpoints=tuple((mid, f.row_version, f.content_ciphertext) for mid, f in filas.items()),
            target=(target.id, target.row_version, target.payload_ciphertext,
                    (target.endpoint_low, target.endpoint_high)),
            consuming=consuming)
        return LinkProposalOutcome(
            proposal_id, actual.a_id, actual.b_id,
            self._preview(actual.a_id, actual.b_id, contents, reconfirm=True), reconfirms=link_id,
            contents=(contents[actual.a_id], contents[actual.b_id]))

    # --- aclaración de enlace ligada a la sesión (M2-D2) ------------------------

    def _state_of(self, row: ClarificationRow, now: datetime) -> ClarificationState:
        try:
            envelope: MemoryLinkClarificationEnvelope | None = self._clarification_verifier.open(
                self._owner, clarification_id=row.id, session_id=row.session_id,
                payload_ciphertext=row.payload_ciphertext)
        except LinkIntegrityError:
            envelope = None
        return ClarificationState(
            clarification_id=row.id, row_version=row.row_version, payload=row.payload_ciphertext,
            expires_at=row.expires_at, envelope=envelope, vigente=row.expires_at > now)

    async def begin_clarification(
        self, session_id: str, sides: tuple[tuple[tuple[str, int], ...], tuple[tuple[str, int], ...]]
    ) -> ClarificationState:
        """Crea la aclaración de una orden ambigua con la lista de cada lado
        (id + versión, en el ORDEN en que se listará). Un lado de un solo
        candidato nace elegido; el primer lado con varios es el que se
        muestra. En UNA transacción con la reserva global: purga oportunista
        de aclaraciones vencidas del propietario, comprobación PREVIA del
        límite de propuestas (sin consumir un evento: la aclaración no propone
        nada), todos los candidatos vigentes y permitidos, la fila y la
        retirada del ledger de la sesión. Sin temporizadores.

        Lanza `PendingProposalExistsError` (sesión ocupada, también por un
        recordatorio), `ProposalRateLimitedError`,
        `LinkEndpointUnavailableError` o `MemoryConflictError`; en todos los
        casos no queda nada."""
        now = self._clock()
        allowed = tuple(s.value for s in LINKABLE_SENSITIVITIES)
        clarification_id = uuid.uuid4().hex
        primero_pendiente = next((i for i, lado in enumerate(sides) if len(lado) > 1), None)
        if primero_pendiente is None:
            raise ValueError("una aclaración necesita un lado con varios candidatos")
        lados = tuple(
            ClarificationSide(
                candidates=tuple(ClarificationCandidate(id=mid, v=v) for mid, v in lado),
                chosen=0 if len(lado) == 1 else None, shown=i == primero_pendiente)
            for i, lado in enumerate(sides)
        )
        envelope = MemoryLinkClarificationEnvelope(
            clarification_id=clarification_id, owner_id=self._owner, session_id=session_id,
            sides=(lados[0], lados[1]))
        row = ClarificationRow(
            id=clarification_id, owner_id=self._owner, session_id=session_id,
            payload_ciphertext=self._clarification_verifier.seal(envelope),
            created_at=now, updated_at=now, expires_at=now + self._ttl, row_version=0)
        requeridos = tuple(candidato for lado in sides for candidato in lado)

        def insert(conn: sqlite3.Connection) -> None:
            purge_expired_clarifications_on_conn(conn, self._owner, now)
            if count_shown_last_hour(conn, self._owner, now) >= self._max_per_hour:
                raise ProposalRateLimitedError(
                    "Ya te propuse un par de cosas hace poco; ahorita no te interrumpo más.")
            fallo = check_clarification_candidates_on_conn(conn, self._owner, requeridos, allowed)
            if fallo == "candidate_unavailable":
                raise LinkEndpointUnavailableError(ENDPOINT_UNAVAILABLE_MESSAGE)
            if fallo == "candidate_changed":
                raise MemoryConflictError(ENDPOINT_CHANGED_MESSAGE)
            insert_clarification_on_conn(conn, row)
            # El ledger lo retira `reserve`, que envuelve esta inserción
            # (M2-D3): crear cualquier interacción cierra la ventana anterior.

        reserved = await self._reservations.reserve(
            self._owner, session_id, "memory", clarification_id, now, row.expires_at,
            insert_fn=insert)
        if not reserved:
            raise PendingProposalExistsError("Ya hay algo pendiente en esta sesión.")
        return self._state_of(row, now)

    async def has_clarification(self, session_id: str) -> bool:
        """¿Hay en ESTA sesión una aclaración VIGENTE? Una vencida no captura
        mensajes nuevos."""
        return await self._clarifications.exists_active(self._owner, session_id, self._clock())

    async def clarification_of(self, session_id: str) -> ClarificationState | None:
        """La aclaración de la sesión, vigente o no (una sola lectura por turno;
        quien la atiende decide). `envelope` None si la carga no verifica."""
        row = await self._clarifications.get_by_session(self._owner, session_id)
        return None if row is None else self._state_of(row, self._clock())

    async def clarification_labels(self, state: ClarificationState, side: int) -> tuple[str, ...]:
        """Etiquetas de la lista de un lado, en el orden mostrado, releídas con
        la versión que el usuario vio. La puerta de sensibilidad se comprueba en la
        fila ANTES de abrir el sobre. Lanza `LinkEndpointUnavailableError` (no
        existe, no está activo o ya no es relacionable) o `MemoryConflictError`
        (cambió): nunca se muestra una versión distinta de la sellada."""
        assert state.envelope is not None
        etiquetas: list[str] = []
        for candidato in state.envelope.sides[side].candidates:
            row = await self._memories.get(self._owner, candidato.id)
            if (row is None or row.status != "active"
                    or Sensitivity(row.sensitivity) not in LINKABLE_SENSITIVITIES):
                raise LinkEndpointUnavailableError(ENDPOINT_UNAVAILABLE_MESSAGE)
            if row.row_version != candidato.v:
                raise MemoryConflictError(ENDPOINT_CHANGED_MESSAGE)
            etiquetas.append(self._content(row)[:PREVIEW_CHARS])
        return tuple(etiquetas)

    async def choose_in_clarification(
        self, session_id: str, state: ClarificationState, position: int
    ) -> ClarificationChoice:
        """Elige la posición `position` (desde 1) del lado pendiente. Elegir
        no crea nada: si queda otro lado, se persiste con CAS y ese lado pasa
        a la vista (sin renovar el vencimiento); si no, devuelve lo que la
        propuesta debe consumir. En los dos casos se exige que la lista ENTERA
        del lado elegido siga vigente (id + versión + permitido): si cambió
        cualquiera de sus candidatos, elegir sobre ella sería elegir sobre una
        lista distinta de la que el usuario vio."""
        envelope = state.envelope
        assert envelope is not None
        pendiente = envelope.pendiente
        lado = envelope.sides[pendiente]
        indice = position - 1
        if not 0 <= indice < len(lado.candidates):
            raise ValueError("posición fuera de la lista")
        elegido = ClarificationSide(candidates=lado.candidates, chosen=indice, shown=True)
        lados = list(envelope.sides)
        lados[pendiente] = elegido
        requeridos = tuple((c.id, c.v) for c in lado.candidates)
        siguiente = next(
            (i for i in range(pendiente + 1, len(lados)) if lados[i].chosen is None), None)
        allowed = tuple(s.value for s in LINKABLE_SENSITIVITIES)
        if siguiente is None:
            # Completar no persiste nada, pero tampoco se acepta sobre una lista
            # distinta de la mostrada: sin esto, una respuesta que termina sin
            # consumir (mismo recuerdo, ya relacionados) contestaría sobre una
            # lista que cambió. La comprobación de la transacción que consume
            # la aclaración sigue siendo la autoritativa.
            resultado = await self._clarifications.check_choice(
                self._owner, session_id, state.clarification_id, state.row_version,
                state.payload, self._clock(), required=requeridos,
                allowed_sensitivities=allowed)
            if resultado != "ok":
                return ClarificationChoice(resultado)
            a, b = (_elegido_de(lados[0]), _elegido_de(lados[1]))
            return ClarificationChoice("complete", state=state, consumption=ClarificationConsumption(
                state=state, a=a, b=b, required=requeridos))
        lados[siguiente] = ClarificationSide(candidates=lados[siguiente].candidates, shown=True)
        requeridos += tuple((c.id, c.v) for c in lados[siguiente].candidates)
        nuevo = MemoryLinkClarificationEnvelope(
            clarification_id=envelope.clarification_id, owner_id=envelope.owner_id,
            session_id=envelope.session_id, sides=(lados[0], lados[1]))
        carga = self._clarification_verifier.seal(nuevo)
        now = self._clock()
        resultado = await self._clarifications.choose(
            self._owner, session_id, state.clarification_id, state.row_version, state.payload,
            carga, now, required=requeridos, allowed_sensitivities=allowed)
        if resultado != "ok":
            return ClarificationChoice(resultado)
        return ClarificationChoice("advanced", state=ClarificationState(
            clarification_id=state.clarification_id, row_version=state.row_version + 1,
            payload=carga, expires_at=state.expires_at, envelope=nuevo, vigente=True))

    async def cancel_clarification(self, session_id: str, state: ClarificationState) -> bool:
        """Cancelación decidida por quien llama, condicionada a la aclaración
        tal como se leyó (id + `row_version`). False si perdió la carrera: no
        toca el estado ganador ni su reserva."""
        return await self._clarifications.delete_by_ref(
            self._owner, session_id, state.clarification_id, state.row_version)

    # --- confirmar y rechazar ----------------------------------------------------

    async def has_pending(self, session_id: str) -> bool:
        """¿Hay en ESTA sesión una propuesta de enlace sin caducar? (M2-D: la
        conversación la atiende antes que cualquier otra cosa.)"""
        return await self._links.find_pending_by_session(
            self._owner, session_id, self._clock()) is not None

    async def has_proposal(self, session_id: str) -> bool:
        """¿Hay en ESTA sesión una propuesta de enlace, caducada o no? Quien
        confirma decide si caducó; así un «sí» que llega justo al caducar
        recibe una respuesta honesta en lugar de perderse."""
        return await self._links.find_proposal_by_session(self._owner, session_id) is not None

    async def pending_outcome(self, session_id: str) -> LinkProposalOutcome | None:
        """La propuesta VIGENTE de la sesión, reconstruida para volver a
        mostrarla: abre la carga (misma verificación del par), relee los dos
        extremos con la puerta P2 y exige las versiones selladas. None si no
        hay propuesta vigente. Si no se puede verificar, LinkIntegrityError;
        si un extremo ya no es el que se mostró, LinkEndpointUnavailableError
        o MemoryConflictError. Nunca muestra una versión distinta de la que
        se confirmaría."""
        pending = await self._links.find_pending_by_session(self._owner, session_id, self._clock())
        if pending is None:
            return None
        envelope = self.open_payload(pending)
        filas = await self._endpoint_rows(envelope.a_id, envelope.b_id)
        if (filas[envelope.a_id].row_version != envelope.a_version
                or filas[envelope.b_id].row_version != envelope.b_version):
            raise MemoryConflictError(ENDPOINT_CHANGED_MESSAGE)
        contents = {mid: self._content(fila) for mid, fila in filas.items()}
        return LinkProposalOutcome(
            pending.id, envelope.a_id, envelope.b_id,
            self._preview(envelope.a_id, envelope.b_id, contents,
                          reconfirm=envelope.reconfirms is not None),
            reconfirms=envelope.reconfirms,
            contents=(contents[envelope.a_id], contents[envelope.b_id]))

    async def discard_replay(self, session_id: str) -> None:
        """Retira la ventana de reproducción del «sí» de la sesión (M2-D): tras
        una respuesta de la ruta de relaciones, un «sí» ya no puede reproducir
        la confirmación de OTRA operación anterior. Solo metadatos."""

        def work(conn: sqlite3.Connection) -> None:
            with transaction(conn, immediate=True):
                delete_confirm_ledger_on_conn(conn, self._owner, session_id)

        await self._links.db.run(work)

    async def active_link_between(self, a_id: str, b_id: str) -> MemoryLinkView | None:
        """Vista del enlace ACTIVO entre dos recuerdos (vigente o
        desactualizado), o None. Abre como mucho la carga y los dos extremos
        revelables, como el listado."""
        if a_id == b_id:
            return None
        low, high = self.pair_of(a_id, b_id)
        row = await self._links.find_active_by_pair(self._owner, low, high)
        return None if row is None else await self._view(row)

    async def confirm(self, session_id: str) -> LinkConfirmResult:
        now = self._clock()
        pending = await self._links.find_proposal_by_session(self._owner, session_id)
        if pending is None:
            return LinkConfirmResult("no_proposal")
        intento = pending.id
        try:
            envelope = self.open_payload(pending)
        except LinkIntegrityError:
            logger.warning("Enlaces: propuesta %s con carga discordante; no se activa.", pending.id)
            return LinkConfirmResult("discordant", attempted_proposal_id=intento)
        pair = (pending.endpoint_low, pending.endpoint_high)
        if envelope.reconfirms is not None:
            target = await self._links.get(self._owner, envelope.reconfirms)
            if target is None or target.status != "active":
                await self._links.delete_proposal(self._owner, session_id, pending.id)
                return LinkConfirmResult("link_gone")
            # El objetivo se AUTENTICA antes de resellarlo: una carga que no
            # abre, de otro enlace o con otro par no se resella ni se repara,
            # y la propuesta NO se consume (queda para rechazarla o expirar).
            try:
                actual = self.open_payload(target)
            except LinkIntegrityError:
                logger.warning(
                    "Enlaces: el enlace %s a reconfirmar tiene carga discordante; no se resella.",
                    target.id)
                return LinkConfirmResult("target_discordant")
            if ({actual.a_id, actual.b_id} != {envelope.a_id, envelope.b_id}
                    or (target.endpoint_low, target.endpoint_high) != pair):
                return LinkConfirmResult("target_discordant")
            resellada = envelope.model_copy(update={"link_id": target.id, "reconfirms": None})
            outcome = await self._links.reseal_active(
                self._owner, session_id, pending.id, pending.row_version, target.id,
                target.row_version, a_id=envelope.a_id, a_version=envelope.a_version,
                b_id=envelope.b_id, b_version=envelope.b_version, pair=pair,
                new_payload=self.seal_payload(resellada),
                expected_proposal_payload=pending.payload_ciphertext,
                expected_target_payload=target.payload_ciphertext, now=now,
                ledger_expires=now + self._ttl)
            if outcome != "reconfirmed":
                return LinkConfirmResult(outcome, attempted_proposal_id=intento)
            link_id = target.id
        else:
            outcome = await self._links.activate(
                self._owner, session_id, pending.id, pending.row_version,
                a_id=envelope.a_id, a_version=envelope.a_version,
                b_id=envelope.b_id, b_version=envelope.b_version, pair=pair,
                expected_payload=pending.payload_ciphertext, now=now,
                ledger_expires=now + self._ttl)
            if outcome != "activated":
                return LinkConfirmResult(outcome, attempted_proposal_id=intento)
            link_id = pending.id
        # La operación YA ocurrió: su evidencia sale de ella. El estado
        # posterior se lee aparte y puede ser distinto (un olvido justo
        # después retira el enlace); no se reconstruye contenido olvidado.
        evidence = MemoryEvidence(
            action_kind=MemoryActionKind.LINK_SAVED, action_id=link_id,
            status="ok", occurred_at=now)
        posterior = await self._links.get(self._owner, link_id)
        if posterior is None or posterior.status != "active":
            return LinkConfirmResult(outcome, evidence=evidence, view=None,
                                     link_id=link_id, estado_posterior="retirado")
        view = await self._view(posterior)
        return LinkConfirmResult(
            outcome, evidence=evidence, view=view, link_id=link_id,
            estado_posterior="vigente" if view.vigente else "desactualizado")

    async def link_state(self, link_id: str, expected_version: int) -> str:
        """Estado ACTUAL del enlace frente a la versión que dejó una operación
        anterior. Solo LEE; nunca crea ni resella nada.

        'vigente' | 'desactualizado' (un extremo cambió) | 'cambiado' (la
        relación volvió a cambiar desde aquella operación) | 'ausente' (se
        olvidó o se desvinculó)."""
        row = await self._links.get(self._owner, link_id)
        if row is None or row.status != "active":
            return "ausente"
        if row.row_version != expected_version:
            return "cambiado"
        view = await self._view(row)
        return "vigente" if view.vigente else "desactualizado"

    async def reject(self, session_id: str) -> bool:
        return (await self.reject_detallado(session_id))[0]

    async def reject_detallado(
        self, session_id: str, *,
        al_borrar: Callable[
            [ProvenanceKind | None], Awaitable[None]] | None = None,
    ) -> tuple[bool, ProvenanceKind | None]:
        """Rechaza y dice de dónde venía la propuesta **que se borró**.

        La procedencia sale del sobre AUTENTICADO de esa misma fila, y solo se
        devuelve si el borrado por id se consumó: si entre leer y borrar otra
        cosa la sustituyó, no se atribuye el rechazo a la fila que se leyó
        antes. Una carga que no abre devuelve `None`: origen no verificable,
        nunca uno supuesto.

        `al_borrar` corre con esa procedencia **dentro del mismo trabajo
        inabandonable que el borrado**: el efecto y su consecuencia se
        resuelven juntos, así que una cancelación que llegue cuando la
        transacción ya confirmó no puede dejar el borrado consumado sin
        registrar lo que se sigue de él. La lectura previa sigue siendo
        cancelable: cancelar ANTES del borrado no borra nada."""
        pending = await self._links.find_proposal_by_session(self._owner, session_id)
        if pending is None:
            return False, None
        try:
            procedencia = self.open_payload(pending).provenance_kind
        except LinkIntegrityError:
            procedencia = None

        async def efecto() -> tuple[bool, ProvenanceKind | None]:
            if not await self._links.delete_proposal(
                    self._owner, session_id, pending.id):
                return False, None
            if al_borrar is not None:
                await al_borrar(procedencia)
            return True, procedencia

        return await sin_abandonar(efecto())

    # --- listar, mostrar, desvincular --------------------------------------------

    def _endpoint_view(self, memory_id: str, row: MemoryRow | None) -> LinkEndpointView:
        if row is None or row.status != "active":
            return LinkEndpointView(memory_id=memory_id, label="(no existe)", available=False)
        sensitivity = Sensitivity(row.sensitivity)
        revelable = sensitivity in LINKABLE_SENSITIVITIES
        label = self._content(row)[:PREVIEW_CHARS] if revelable else "(privado)"
        return LinkEndpointView(
            memory_id=memory_id, memory_class=MemoryClass(row.class_), sensitivity=sensitivity,
            category_general=CategoryGeneral(row.category_general), label=label, available=revelable)

    async def _view(self, row: MemoryLinkRow) -> MemoryLinkView:
        try:
            envelope = self.open_payload(row)
        except LinkIntegrityError:
            logger.warning("Enlaces: fila %s con carga discordante; no se presenta como vigente.", row.id)
            vacio = LinkEndpointView(memory_id="", label="(no disponible)", available=False)
            return MemoryLinkView(
                link_id=row.id, kind=LinkKind.RELACIONADO_CON, a=vacio, b=vacio,
                date=row.created_at.date().isoformat(),
                # M2-E: una carga que no autentica NO permite afirmar una
                # procedencia. `None` significa origen no verificable; antes
                # se presentaba `EXPLICIT_REQUEST` supuesto.
                provenance_kind=None,
                vigente=False, motivo="carga_discordante", row_version=row.row_version)
        fila_a = await self._memories.get(self._owner, envelope.a_id)
        fila_b = await self._memories.get(self._owner, envelope.b_id)
        motivo = motivo_de_vigencia(
            envelope,
            None if fila_a is None else (fila_a.status, fila_a.row_version),
            None if fila_b is None else (fila_b.status, fila_b.row_version))
        return MemoryLinkView(
            link_id=row.id, kind=envelope.link_kind,
            a=self._endpoint_view(envelope.a_id, fila_a), b=self._endpoint_view(envelope.b_id, fila_b),
            date=row.created_at.date().isoformat(), provenance_kind=envelope.provenance_kind,
            vigente=motivo is None, motivo=motivo, row_version=row.row_version)

    async def list(self, *, limit: int = 20, after: LinkKeyset | None = None) -> LinkPage:
        """Listado acotado por keyset; abre como mucho dos sobres por enlace
        listado y ninguno de un extremo no revelable."""
        rows, siguiente = await self._links.list_active_page(self._owner, limit=limit, after=after)
        return LinkPage(tuple([await self._view(r) for r in rows]), siguiente)

    async def show(self, link_id: str) -> MemoryLinkView:
        row = await self._links.get(self._owner, link_id)
        if row is None or row.status != "active":
            raise LinkNotFoundError("Ese enlace no existe.")
        return await self._view(row)

    async def resolve_prefix(self, prefix: str) -> str:
        """Id completo de un enlace activo a partir de un prefijo único."""
        ids = await self._links.find_active_ids_by_prefix(self._owner, prefix)
        if len(ids) != 1:
            raise LinkNotFoundError(
                f"Identificador de enlace ambiguo o inexistente: {prefix!r} ({len(ids)} coincidencias).")
        return ids[0]

    async def unlink(self, link_id: str) -> MemoryEvidence:
        """Desvincular: borra el enlace activo con su versión exacta. No toca
        ningún recuerdo ni deja copia."""
        now = self._clock()
        row = await self._links.get(self._owner, link_id)
        if row is None or row.status != "active":
            raise LinkNotFoundError("Ese enlace no existe.")
        if not await self._links.delete_active(self._owner, link_id, expected_version=row.row_version):
            raise LinkNotFoundError("Ese enlace cambió o ya no existe; no lo desvinculé.")
        return MemoryEvidence(
            action_kind=MemoryActionKind.LINK_REMOVED, action_id=link_id, status="ok", occurred_at=now)
