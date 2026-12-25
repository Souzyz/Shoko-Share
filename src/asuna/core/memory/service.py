"""MemoryService: operaciones deterministas de memoria funcional.

- El contenido se cifra (sobre autenticado) antes de tocar SQLite; nada
  personal en claro, logs, errores ni repr.
- Confirmación explícita; reforzada (private/highly_sensitive) con etapas
  PERSISTIDAS: una confirmación normal jamás activa un recuerdo sensible.
- Una sola propuesta global por sesión (reserva) + máximo de propuestas por
  hora (rate-limit), todo atómico en la transacción de creación.
- Rechazar deja una exclusión (huella HMAC del contenido, dominio propio,
  90 días); jamás el texto.
- Corregir reemplaza el target en sitio (sin copia del contenido anterior),
  con precondición de versión.
- El LLM solo puede sugerir everyday/personal; el núcleo descarta lo
  clasificado como sensible.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from asuna.core.memory.canonicalize import (
    canonicalize,
    extract_terms,
    normalize_content,
)
from asuna.core.memory.classify import classify, classify_suggestion
from asuna.core.memory.envelope import MemoryEnvelopeCrypto
from asuna.core.memory.links import link_endpoint_digest
from asuna.core.memory.models import (
    AMBIENT_SENSITIVITIES,
    CategoryGeneral,
    ConfirmReference,
    CredentialInMemoryError,
    DuplicateMemoryError,
    ExcludedMemoryError,
    HistoricalConfirmation,
    InvalidTransitionError,
    MemoryActionKind,
    MemoryCandidate,
    MemoryClass,
    MemoryConflictError,
    MemoryEnvelope,
    MemoryError,
    MemoryEvidence,
    MemoryNotFoundError,
    NoPendingProposalError,
    PendingProposalExistsError,
    ProposalKind,
    ProposalNotConfirmableError,
    ProposalRateLimitedError,
    ProvenanceKind,
    Sensitivity,
)
from asuna.security.crypto import FieldCrypto
from asuna.security.keyed_digest import (
    DOMAIN_CANONICAL,
    DOMAIN_EXCLUSION,
    DOMAIN_SEARCH,
    KeyedDigest,
)
from asuna.security.redaction import contains_secret_material
from asuna.storage.repos.memories import (
    MemoriaKeyset,
    MemoriesRepo,
    MemoryRow,
    active_version_on_conn,
    delete_expired_proposals_on_conn,
    insert_proposal_on_conn,
)
from asuna.storage.repos.memory_confirm_ledger import (
    MEMORY_KINDS,
    MemoryConfirmLedgerRepo,
)
from asuna.storage.repos.memory_exclusions import MemoryExclusionsRepo
from asuna.storage.repos.proposal_reservations import ProposalReservationsRepo
from asuna.storage.repos.proposal_shown_events import (
    count_shown_last_hour,
    insert_shown_event,
)
from asuna.storage.timefmt import utc_now

_CLASS_LABEL = {
    MemoryClass.PREFERENCE: "preferencia",
    MemoryClass.PERSON: "persona",
    MemoryClass.COMMITMENT: "compromiso",
    MemoryClass.ROUTINE: "rutina",
    MemoryClass.PROJECT: "proyecto",
    MemoryClass.DECISION: "decisión",
    MemoryClass.PRACTICAL_FACT: "dato",
    MemoryClass.LIFE_CONTEXT: "contexto",
}


class MemoryProposalOutcome(BaseModel):
    """Estado de una propuesta de memoria. `repr` sin contenido: las líneas
    de vista previa (con contenido) solo se muestran al usuario en el momento."""

    model_config = ConfigDict(frozen=True)

    stage: Literal["preview", "reinforced_preview"]
    preview_lines: tuple[str, ...]
    action_id: str
    reinforced: bool

    def __repr__(self) -> str:
        return (
            f"MemoryProposalOutcome(stage={self.stage!r}, "
            f"reinforced={self.reinforced})"
        )

    def __str__(self) -> str:
        return self.__repr__()


class MemoryView(BaseModel):
    """Vista en memoria con contenido descifrado. Repr sin contenido."""

    model_config = ConfigDict(frozen=True)

    id: str
    content: str
    memory_class: MemoryClass
    sensitivity: Sensitivity
    category_general: CategoryGeneral
    title: str = ""
    date: str = ""
    review_due: str | None = None

    def __repr__(self) -> str:
        return (
            f"MemoryView(id={self.id!r}, class={self.memory_class.value}, "
            f"sensitivity={self.sensitivity.value})"
        )

    def __str__(self) -> str:
        return self.__repr__()


class MemoryProposalView(BaseModel):
    """Propuesta pendiente, con su contenido. Repr sin contenido."""

    model_config = ConfigDict(frozen=True)

    action_id: str
    row_version: int
    kind: Literal["create", "correct"]
    content: str = Field(repr=False)
    memory_class: MemoryClass
    sensitivity: Sensitivity
    # True: es sensible y ya hubo un primer sí; falta el segundo.
    last_step: bool = False
    # Las líneas que la conversación añade al texto de la respuesta.
    preview_lines: tuple[str, ...] = Field(default=(), repr=False)


class _CorrectionTargetGoneError(MemoryNotFoundError):
    """El recuerdo a corregir desapareció antes de confirmar; la propuesta ya
    se consumió y su reserva se liberó."""


class _CorrectionTargetChangedError(MemoryConflictError):
    """El recuerdo a corregir cambió de versión antes de confirmar; la
    propuesta ya se consumió y su reserva se liberó."""


@dataclass
class ConfirmResult:
    # Desenlaces de la ruta versionada `confirm_ref` en los que la propuesta se
    # consumió sin guardar ni corregir nada (la conversacional lanza en su
    # lugar DuplicateMemoryError / MemoryNotFoundError / MemoryConflictError):
    # - "duplicate": ya existe otro recuerdo activo igual en la misma clase;
    # - "target_gone": el recuerdo a corregir se olvidó antes de confirmar;
    # - "target_changed": el recuerdo a corregir cambió de versión antes.
    kind: Literal[
        "activated", "reinforced_needed", "stale", "duplicate",
        "target_gone", "target_changed",
    ]
    view: MemoryView | None = None
    evidence: MemoryEvidence | None = None
    outcome: MemoryProposalOutcome | None = None
    # True si la evidencia NO se produjo en esta llamada: sale del ledger de
    # una confirmación anterior. Quien renderiza decide el canal por ESTO, no
    # por el nombre del manejador que recibió el resultado.
    replayed: bool = False


class InventoryEntry(BaseModel):
    model_config = ConfigDict(frozen=True)

    category: CategoryGeneral
    count: int = 0
    titles: tuple[str, ...] = ()


class MemorySummary(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    memory_class: MemoryClass
    category_general: CategoryGeneral
    sensitivity: Sensitivity
    label: str
    review_due: str | None = None
    # Metadatos seguros para construir referencias versionadas en la interfaz.
    row_version: int = 0
    date: str = ""


class MemorySummariesPage(BaseModel):
    """Una página del inventario activo (consolidación pre-voz): resúmenes en
    el orden total del inventario, cursor de la siguiente página (None al
    final), conteos por categoría y total, todos sin contenido. Repr solo con
    conteos."""

    model_config = ConfigDict(frozen=True)

    items: tuple[MemorySummary, ...] = ()
    siguiente: MemoriaKeyset | None = None
    conteos: dict[str, int] = Field(default_factory=dict)
    total: int = 0

    def __repr__(self) -> str:
        return (
            f"MemorySummariesPage(items={len(self.items)}, total={self.total}, "
            f"siguiente={self.siguiente is not None})"
        )

    def __str__(self) -> str:
        return self.__repr__()


class MemoryCandidateRef(BaseModel):
    """Referencia segura a un recuerdo candidato en resolución ambigua. La
    etiqueta respeta la puerta de sensibilidad."""

    model_config = ConfigDict(frozen=True)

    id: str
    row_version: int
    memory_class: MemoryClass
    category_general: CategoryGeneral
    sensitivity: Sensitivity
    label: str

    def __repr__(self) -> str:  # sin id ni etiqueta: la etiqueta es contenido
        return (
            f"MemoryCandidateRef(row_version={self.row_version}, "
            f"class={self.memory_class.value}, sensitivity={self.sensitivity.value})"
        )

    def __str__(self) -> str:
        return self.__repr__()


class MemoryService:
    def __init__(
        self,
        memories: MemoriesRepo,
        exclusions: MemoryExclusionsRepo,
        reservations: ProposalReservationsRepo,
        crypto: FieldCrypto,
        digest: KeyedDigest,
        *,
        owner_id: str,
        proposal_ttl_minutes: int = 10,
        exclusion_days: int = 90,
        max_proposals_per_hour: int = 2,
        review_days: int = 90,
        selections=None,
        ledger: MemoryConfirmLedgerRepo | None = None,
        clock=None,
    ) -> None:
        self._memories = memories
        self._exclusions = exclusions
        self._reservations = reservations
        self._envelope = MemoryEnvelopeCrypto(crypto)
        self._digest = digest
        self._owner = owner_id
        # Ledger de idempotencia de confirmaciones. Comparte la Database de
        # los repos; si no se inyecta, se deriva del repo de memorias.
        self._ledger = (
            ledger if ledger is not None
            else MemoryConfirmLedgerRepo(memories.db)
        )
        self._ttl = timedelta(minutes=proposal_ttl_minutes)
        self._exclusion_days = exclusion_days
        self._max_per_hour = max_proposals_per_hour
        self._review_days = review_days
        # Repositorio de selecciones pendientes (resolución/corrección/olvido
        # conversacional multi-turno). None en pruebas que no lo usan.
        self._selections = selections
        self._clock = clock if clock is not None else utc_now

    # ------------------------------------------------------------------
    # Digests
    # ------------------------------------------------------------------

    def _canonical_hmac(self, class_: MemoryClass, content: str) -> bytes:
        return self._digest.digest(
            DOMAIN_CANONICAL, self._owner, class_.value, canonicalize(content)
        )

    def _exclusion_hmac(self, class_: MemoryClass, content: str) -> bytes:
        return self._digest.digest(
            DOMAIN_EXCLUSION, self._owner, class_.value, canonicalize(content)
        )

    def _term_hmacs(self, content: str) -> tuple[bytes, ...]:
        return tuple(
            self._digest.digest(DOMAIN_SEARCH, self._owner, "", term)
            for term in extract_terms(content)
        )

    # ------------------------------------------------------------------
    # Propuesta
    # ------------------------------------------------------------------

    async def propose(
        self, session_id: str, candidate: MemoryCandidate
    ) -> MemoryProposalOutcome:
        now = self._clock()
        content = normalize_content(candidate.content)
        if contains_secret_material(content, ()):
            raise CredentialInMemoryError(
                "Eso parece una credencial; no lo guardo. Mejor en tu gestor "
                "de contraseñas."
            )
        if candidate.provenance_kind is ProvenanceKind.LLM_SUGGESTED:
            # El LLM solo puede sugerir formas cotidianas reconocidas por la
            # allowlist positiva; lo sensible o ambiguo se descarta (no basta
            # la ausencia de señal negativa).
            suggested = classify_suggestion(content, candidate.memory_class)
            if suggested is None:
                raise MemoryError("Sugerencia sensible o ambigua descartada.")
            category, sensitivity = suggested
        else:
            category, sensitivity = classify(content, candidate.memory_class)

        canonical_hmac = self._canonical_hmac(candidate.memory_class, content)
        if await self._memories.dedup_exists(
            self._owner, candidate.memory_class.value, canonical_hmac
        ):
            raise DuplicateMemoryError("Ya recuerdo algo igual en esa clase.")
        excl_hmac = self._exclusion_hmac(candidate.memory_class, content)
        if await self._exclusions.is_excluded(self._owner, excl_hmac, now):
            raise ExcludedMemoryError(
                "Rechazaste guardar esto hace poco; no lo vuelvo a proponer."
            )

        stage = (
            "awaiting_confirmation"
            if sensitivity in AMBIENT_SENSITIVITIES
            else "awaiting_first"
        )
        memory_id = uuid.uuid4().hex
        envelope = MemoryEnvelope(
            memory_id=memory_id,
            owner_id=self._owner,
            memory_class=candidate.memory_class,
            sensitivity=sensitivity,
            provenance_kind=candidate.provenance_kind,
            provenance_at=now.date().isoformat(),
            content=content,
            title=candidate.title[:200],
            reason=candidate.reason,
        )
        row = MemoryRow(
            id=memory_id,
            owner_id=self._owner,
            status="proposed",
            **{"class": candidate.memory_class.value},
            sensitivity=sensitivity.value,
            confirmation_stage=stage,
            proposal_kind=ProposalKind.CREATE.value,
            content_ciphertext=self._envelope.seal(envelope),
            canonical_hmac=canonical_hmac,
            category_general=category.value,
            created_at=now,
            updated_at=now,
            expires_at=now + self._ttl,
            session_id=session_id,
            idempotency_key=f"mem:{self._owner}:{memory_id}",
        )
        terms = self._term_hmacs(content)
        # El límite es para lo que Shoko propone sola. Lo que el usuario pide
        # guardar no lo interrumpe: ni lo gasta ni lo obedece.
        interrupts = candidate.provenance_kind is ProvenanceKind.LLM_SUGGESTED

        def insert(conn) -> None:  # noqa: ANN001
            # Rate-limit y evento de "mostrada" en la MISMA transacción.
            if interrupts and count_shown_last_hour(conn, self._owner, now) >= self._max_per_hour:
                raise ProposalRateLimitedError(
                    "Ya te propuse un par de cosas hace poco; ahorita no te "
                    "interrumpo más."
                )
            # Autocura: quita una propuesta EXPIRADA de esta sesión antes de
            # insertar la nueva (evita el choque con el índice UNIQUE parcial).
            delete_expired_proposals_on_conn(conn, self._owner, session_id, now)
            insert_proposal_on_conn(conn, row, terms)
            if interrupts:
                insert_shown_event(conn, self._owner, session_id, now)

        reserved = await self._reservations.reserve(
            self._owner, session_id, "memory", memory_id, now,
            now + self._ttl, insert_fn=insert,
        )
        if not reserved:
            raise PendingProposalExistsError(
                "Ya hay una propuesta pendiente en esta sesión; confírmala, "
                "recházala o pide cancelarla antes de proponer otra."
            )
        return self._outcome(
            row, envelope, category, sensitivity, reinforced=stage != "awaiting_confirmation",
        )

    def _correction_proposal(
        self,
        target: MemoryRow,
        target_version: int,
        new_content: str,
        session_id: str,
        now: datetime,
    ) -> tuple[
        MemoryRow, MemoryEnvelope, CategoryGeneral, Sensitivity,
        tuple[bytes, ...],
    ]:
        """Construye la propuesta de corrección (validación de credencial,
        clasificación, sobre cifrado, fila y términos) SIN tocar storage.
        `target_version` es LA VERSIÓN RECIBIDA por el llamador (la vigente en
        la ruta conversacional; la que el usuario VIO en la ruta versionada de
        Desktop) — jamás se re-lee aquí. Compartido por ambas rutas: cero
        duplicación de cifrado/clasificación/construcción."""
        content = normalize_content(new_content)
        if contains_secret_material(content, ()):
            raise CredentialInMemoryError("Eso parece una credencial; no lo guardo.")
        target_class = MemoryClass(target.class_)
        category, sensitivity = classify(content, target_class)
        stage = (
            "awaiting_confirmation"
            if sensitivity in AMBIENT_SENSITIVITIES
            else "awaiting_first"
        )
        proposal_id = uuid.uuid4().hex
        envelope = MemoryEnvelope(
            memory_id=proposal_id,
            owner_id=self._owner,
            memory_class=target_class,
            sensitivity=sensitivity,
            provenance_kind=ProvenanceKind.CORRECTION,
            provenance_at=now.date().isoformat(),
            content=content,
        )
        row = MemoryRow(
            id=proposal_id,
            owner_id=self._owner,
            status="proposed",
            **{"class": target.class_},
            sensitivity=sensitivity.value,
            confirmation_stage=stage,
            proposal_kind=ProposalKind.CORRECT.value,
            target_id=target.id,
            target_version=target_version,
            content_ciphertext=self._envelope.seal(envelope),
            canonical_hmac=self._canonical_hmac(target_class, content),
            category_general=category.value,
            created_at=now,
            updated_at=now,
            expires_at=now + self._ttl,
            session_id=session_id,
            idempotency_key=f"mem:{self._owner}:{proposal_id}",
        )
        return row, envelope, category, sensitivity, self._term_hmacs(content)

    async def propose_correction(
        self, session_id: str, target_id: str, new_content: str
    ) -> MemoryProposalOutcome:
        """Propuesta de corrección de un recuerdo ACTIVO (nueva confirmación).
        Fija la versión VIGENTE del target al proponer. La pide el usuario, así
        que ni gasta el límite por hora ni lo obedece."""
        now = self._clock()
        target = await self._memories.get(self._owner, target_id)
        if target is None or target.status != "active":
            raise MemoryNotFoundError(
                "El recuerdo que quieres corregir ya no existe."
            )
        row, envelope, category, sensitivity, terms = self._correction_proposal(
            target, target.row_version, new_content, session_id, now
        )

        def insert(conn) -> None:  # noqa: ANN001
            delete_expired_proposals_on_conn(conn, self._owner, session_id, now)
            insert_proposal_on_conn(conn, row, terms)

        reserved = await self._reservations.reserve(
            self._owner, session_id, "memory", row.id, now,
            now + self._ttl, insert_fn=insert,
        )
        if not reserved:
            raise PendingProposalExistsError(
                "Ya hay una propuesta pendiente en esta sesión."
            )
        return self._outcome(
            row, envelope, category, sensitivity,
            reinforced=row.confirmation_stage != "awaiting_confirmation",
            operation="Corregir",
        )

    async def propose_correction_if_version(
        self,
        session_id: str,
        memory_id: str,
        expected_version: int,
        new_content: str,
        *,
        interrupts: bool = True,
    ) -> MemoryProposalOutcome:
        """Propuesta de corrección condicionada a LA VERSIÓN QUE MAX VIO
        (id + `expected_version`): jamás se corrige en silencio una versión más
        nueva que él no vio. Precheck fail-fast fuera de la transacción y
        AUTORIDAD dentro del `BEGIN IMMEDIATE` de la reserva (insert_fn), en
        este orden: target activo (gone) → versión exacta (stale) → rate-limit
        → limpieza de expiradas → inserción → evento de mostrada. Un target
        inexistente u obsoleto nunca se reporta como rate-limited. Cualquier
        excepción revierte reserva, propuesta y evento en la misma transacción.
        La confirmación posterior sigue protegida por el WHERE versionado de
        `apply_correction` (target_version = la versión vista).

        `interrupts=False`: el usuario escribió el texto y pidió guardarlo, así
        que nadie lo interrumpe; ni gasta el límite por hora ni lo obedece."""
        now = self._clock()
        target = await self._memories.get(self._owner, memory_id)
        if target is None or target.status != "active":
            raise MemoryNotFoundError(
                "El recuerdo que quieres corregir ya no existe."
            )
        if target.row_version != expected_version:
            raise MemoryConflictError(
                "Ese recuerdo cambió; no propuse la corrección."
            )
        row, envelope, category, sensitivity, terms = self._correction_proposal(
            target, expected_version, new_content, session_id, now
        )
        # El resultado se construye y VALIDA ANTES de reservar/insertar: ninguna
        # construcción posterior al commit puede fallar (integridad post-commit).
        outcome = self._outcome(
            row, envelope, category, sensitivity,
            reinforced=row.confirmation_stage != "awaiting_confirmation",
            operation="Corregir",
        )

        def insert(conn) -> None:  # noqa: ANN001
            # 1-2. Target activo con la versión EXACTA, en la MISMA conexión
            #      (autoridad transaccional; el precheck es solo fail-fast).
            version = active_version_on_conn(conn, self._owner, memory_id)
            if version is None:
                raise MemoryNotFoundError(
                    "El recuerdo que quieres corregir ya no existe."
                )
            if version != expected_version:
                raise MemoryConflictError(
                    "Ese recuerdo cambió; no propuse la corrección."
                )
            # 3. Rate-limit DESPUÉS del target: gone/stale jamás se disfrazan
            #    de rate-limited.
            if interrupts and count_shown_last_hour(conn, self._owner, now) >= self._max_per_hour:
                raise ProposalRateLimitedError("Ahorita no te interrumpo más.")
            # 4-6.
            delete_expired_proposals_on_conn(conn, self._owner, session_id, now)
            insert_proposal_on_conn(conn, row, terms)
            if interrupts:
                insert_shown_event(conn, self._owner, session_id, now)

        reserved = await self._reservations.reserve(
            self._owner, session_id, "memory", row.id, now,
            now + self._ttl, insert_fn=insert,
        )
        if not reserved:
            raise PendingProposalExistsError(
                "Ya hay una propuesta pendiente en esta sesión."
            )
        return outcome

    # ------------------------------------------------------------------
    # Confirmación / rechazo
    # ------------------------------------------------------------------

    async def _pending(self, session_id: str) -> MemoryRow | None:
        now = self._clock()
        return await self._memories.find_pending_by_session(
            self._owner, session_id, now
        )

    async def pending_outcome(
        self, session_id: str
    ) -> MemoryProposalOutcome | None:
        row = await self._pending(session_id)
        if row is None:
            return None
        envelope = self._open(row)
        return self._outcome(
            row,
            envelope,
            CategoryGeneral(row.category_general),
            Sensitivity(row.sensitivity),
            reinforced=row.confirmation_stage != "awaiting_confirmation",
            operation=(
                "Corregir" if row.proposal_kind == "correct" else "Crear"
            ),
            stage_override=(
                "reinforced_preview"
                if row.confirmation_stage == "awaiting_reinforced"
                else "preview"
            ),
        )

    async def confirm_reference(
        self, session_id: str, *, kinds: tuple[str, ...] = MEMORY_KINDS
    ) -> ConfirmReference | None:
        """La operación confirmada en esta sesión, si su ventana sigue abierta
        y no hay nada pendiente. Solo LEE. `kinds` es obligatorio de hecho:
        cada ruta declara los tipos que sabe atender y no puede recibir el del
        otro. Este es el ÚNICO lector del ledger."""
        now = self._clock()
        if await self._pending(session_id) is not None:
            return None
        fila = await self._ledger.get_active(
            self._owner, session_id, now, kinds=kinds)
        if fila is None:
            return None
        return ConfirmReference(
            session_id=session_id, action_kind=MemoryActionKind(fila.action_kind),
            proposal_id=fila.proposal_id, action_id=fila.action_id,
            occurred_at=fila.occurred_at, link_operation=fila.link_operation,
            link_version=fila.link_version)

    async def recover_confirmation(
        self, session_id: str, *, expected: ConfirmReference | None = None,
        kinds: tuple[str, ...] = MEMORY_KINDS,
    ) -> HistoricalConfirmation | None:
        """RECUPERA el resultado de una confirmación anterior. Jamás activa,
        corrige, resella ni confirma: no llama a `confirm` ni a ninguna
        operación capaz de mutar.

        None si no hay ventana, si venció, si hay algo pendiente en la sesión
        (una interacción nueva tiene prioridad) o si el registro ya no es el
        de `expected`. Nunca ejecuta «la nueva» en lugar de recuperar «la
        anterior»."""
        actual = await self.confirm_reference(session_id, kinds=kinds)
        if actual is None:
            return None
        if expected is not None and actual != expected:
            return None
        return HistoricalConfirmation(
            evidence=MemoryEvidence(
                action_kind=actual.action_kind, action_id=actual.action_id,
                status="ok", occurred_at=actual.occurred_at),
            reference=actual)

    async def still_recoverable(self, reference: ConfirmReference) -> bool:
        """¿La recuperación de `reference` sigue en pie AHORA?

        La respuesta de una recuperación se compone con varias lecturas —el
        registro y, en los enlaces, el estado actual— y entre ellas cabe una
        interacción nueva, un olvido o una desvinculación que la invalidan.
        Esta es la comprobación FINAL: se repite la misma lectura (con las
        prioridades incluidas) y se exige la misma referencia.

        Acota la ventana al tramo entre esta llamada y el envío del texto; no
        promete inmunidad universal ni retractación después de ella."""
        actual = await self.confirm_reference(
            reference.session_id, kinds=(reference.action_kind.value,))
        return actual == reference

    async def close_confirmation(self, session_id: str) -> None:
        """El usuario ya pidió otra cosa: un «sí» posterior no es del de antes."""
        await self._ledger.close(self._owner, session_id)

    async def replay_available(self, session_id: str) -> bool:
        """True si hay un confirm reciente reproducible (ledger vigente) y NO
        hay propuesta viva: repetir un 'sí' devolvería la misma evidencia."""
        now = self._clock()
        if await self._pending(session_id) is not None:
            return False
        return await self._ledger.get_active(
            self._owner, session_id, now, kinds=MEMORY_KINDS) is not None

    async def confirm(self, session_id: str) -> ConfirmResult:
        now = self._clock()
        row = await self._pending(session_id)
        if row is None:
            # Idempotencia: si el usuario repite el "sí" y ya no hay propuesta viva,
            # devolvemos la MISMA evidencia del último confirm de la sesión
            # (ventana no expirada), sin mutar de nuevo ni fingir que no había
            # nada. Fuera de la ventana, sí es "no hay propuesta".
            replay = await self._ledger.get_active(
                self._owner, session_id, now, kinds=MEMORY_KINDS)
            if replay is not None:
                return self._replay_confirm(replay)
            raise NoPendingProposalError(
                "No hay una propuesta de recuerdo vigente que confirmar."
            )
        return await self._confirm_row(row, session_id, now)

    async def confirm_ref(
        self, session_id: str, action_id: str, expected_version: int
    ) -> ConfirmResult:
        """Confirma por referencia versionada completa (id + versión). La
        autoridad es el WHERE atómico de la transición terminal. Si la propuesta
        viva no es la referenciada (sesión reusada) o su versión cambió →
        ConfirmResult(kind='stale'), sin mutar. Doble clic idempotente: si ya no
        hay propuesta viva pero el ledger tiene el confirm de ESTA acción, se
        reproduce la misma evidencia (kind='activated')."""
        now = self._clock()
        row = await self._pending(session_id)
        if row is None:
            replay = await self._ledger.get_active(
                self._owner, session_id, now, kinds=MEMORY_KINDS)
            if replay is not None and replay.proposal_id == action_id:
                return self._replay_confirm(replay)
            return ConfirmResult(kind="stale")
        if row.id != action_id or row.row_version != expected_version:
            return ConfirmResult(kind="stale")
        try:
            return await self._confirm_row(row, session_id, now)
        # En los tres casos el repositorio ya consumió la propuesta y liberó
        # la reserva, en la misma transacción, sin tocar el recuerdo.
        except DuplicateMemoryError:
            return ConfirmResult(kind="duplicate")
        except _CorrectionTargetGoneError:
            return ConfirmResult(kind="target_gone")
        except _CorrectionTargetChangedError:
            return ConfirmResult(kind="target_changed")

    async def reject_ref(
        self, session_id: str, action_id: str, expected_version: int
    ) -> str:
        """Rechaza por referencia versionada. 'ok' si rechazó (deja exclusión);
        'stale' si la propuesta viva no es la referenciada o cambió de versión.
        Una referencia obsoleta jamás toca la reserva del estado nuevo."""
        now = self._clock()
        row = await self._pending(session_id)
        if row is None or row.id != action_id or row.row_version != expected_version:
            return "stale"
        envelope = self._open(row)
        deleted = await self._memories.reject_and_exclude(
            self._owner,
            session_id,
            row.id,
            row.category_general,
            self._exclusion_hmac(MemoryClass(row.class_), envelope.content),
            now,
            now + timedelta(days=self._exclusion_days),
            expected_version=expected_version,
        )
        return "ok" if deleted else "stale"

    async def _confirm_row(
        self, row: MemoryRow, session_id: str, now: datetime
    ) -> ConfirmResult:
        stage = row.confirmation_stage
        if stage == "awaiting_first":
            # Reforzada: primer "confirmo" solo AVANZA la etapa (jamás activa).
            advanced = await self._memories.transition(
                self._owner, row.id, row.row_version,
                updates={"confirmation_stage": "awaiting_reinforced",
                         "updated_at": now},
            )
            if not advanced:
                raise MemoryConflictError("La propuesta cambió; reinténtalo.")
            refreshed = await self._memories.get(self._owner, row.id)
            envelope = self._open(refreshed)
            outcome = self._outcome(
                refreshed, envelope,
                CategoryGeneral(refreshed.category_general),
                Sensitivity(refreshed.sensitivity),
                reinforced=True,
                operation=("Corregir" if row.proposal_kind == "correct" else "Crear"),
                stage_override="reinforced_preview",
            )
            return ConfirmResult(kind="reinforced_needed", outcome=outcome)

        # stage awaiting_confirmation (normal) o awaiting_reinforced (2º sí).
        if row.proposal_kind == "correct":
            return await self._apply_correction(row, session_id, now)
        return await self._activate_create(row, session_id, now)

    def _replay_confirm(self, replay) -> ConfirmResult:  # noqa: ANN001
        """Reconstruye el resultado de un confirm ya consumado desde el ledger
        (idempotencia). La vista es best-effort: si el recuerdo fue olvidado
        después, va None, pero la evidencia (que es lo que respalda la
        afirmación) se preserva intacta."""
        evidence = MemoryEvidence(
            action_kind=MemoryActionKind(replay.action_kind),
            action_id=replay.action_id,
            status="ok",
            occurred_at=replay.occurred_at,
        )
        return ConfirmResult(kind="activated", view=None, evidence=evidence, replayed=True)

    async def _activate_create(
        self, row: MemoryRow, session_id: str, now: datetime
    ) -> ConfirmResult:
        sensitivity = Sensitivity(row.sensitivity)
        review_due = (
            now + timedelta(days=self._review_days)
            if sensitivity is Sensitivity.HIGHLY_SENSITIVE
            else None
        )
        # Activación + liberación de reserva por token + ledger, atómico.
        activated = await self._memories.activate_create(
            self._owner, session_id, row.id, row.row_version, review_due, now,
            ledger_expires=now + self._ttl,
        )
        if activated == "duplicate":
            raise DuplicateMemoryError("Ya recuerdo algo igual en esa clase.")
        if activated != "activated":
            raise MemoryConflictError("La propuesta cambió; reinténtalo.")
        view = await self._view(row.id)
        evidence = MemoryEvidence(
            action_kind=MemoryActionKind.MEMORY_SAVED,
            action_id=row.id,
            status="ok",
            occurred_at=now,
        )
        return ConfirmResult(kind="activated", view=view, evidence=evidence)

    async def _apply_correction(
        self, row: MemoryRow, session_id: str, now: datetime
    ) -> ConfirmResult:
        assert row.target_id is not None and row.target_version is not None
        envelope = self._open(row)
        new_sensitivity = Sensitivity(row.sensitivity)
        new_review_due = (
            now + timedelta(days=self._review_days)
            if new_sensitivity is Sensitivity.HIGHLY_SENSITIVE
            else None
        )
        result = await self._memories.apply_correction(
            self._owner,
            session_id,
            row.id,
            row.target_id,
            row.target_version,
            new_ciphertext=self._reseal_for_target(envelope, row.target_id),
            new_canonical=self._canonical_hmac(
                MemoryClass(row.class_), envelope.content
            ),
            new_terms=self._term_hmacs(envelope.content),
            new_sensitivity=row.sensitivity,
            new_category_general=row.category_general,
            new_review_due=new_review_due,
            now=now,
            ledger_expires=now + self._ttl,
        )
        if result == "target_gone":
            raise _CorrectionTargetGoneError(
                "El recuerdo que ibas a corregir ya no existe; no cambié nada."
            )
        if result == "duplicate":
            raise DuplicateMemoryError(
                "Ya recuerdo algo igual en esa clase; no cambié nada."
            )
        if result == "target_changed":
            raise _CorrectionTargetChangedError(
                "Ese recuerdo cambió desde que empezamos; no lo sobrescribí. "
                "Si quieres, dime otra vez cómo quedaría."
            )
        view = await self._view(row.target_id)
        evidence = MemoryEvidence(
            action_kind=MemoryActionKind.MEMORY_CORRECTED,
            action_id=row.target_id,
            status="ok",
            occurred_at=now,
        )
        return ConfirmResult(kind="activated", view=view, evidence=evidence)

    async def reject(self, session_id: str) -> None:
        now = self._clock()
        row = await self._pending(session_id)
        if row is None:
            raise NoPendingProposalError(
                "No hay una propuesta de recuerdo vigente que rechazar."
            )
        envelope = self._open(row)
        # Exclusión (UPSERT: renueva si expiró) + borrado de la propuesta +
        # liberación de la reserva por token, TODO atómico: nunca queda una
        # exclusión con la propuesta aún confirmable. La huella es HMAC
        # (dominio exclusión), jamás el texto.
        await self._memories.reject_and_exclude(
            self._owner,
            session_id,
            row.id,
            row.category_general,
            self._exclusion_hmac(MemoryClass(row.class_), envelope.content),
            now,
            now + timedelta(days=self._exclusion_days),
        )

    async def cancel(self, session_id: str) -> None:
        """Cancela la propuesta sin excluir (p. ej. 'olvídalo')."""
        row = await self._pending(session_id)
        if row is None:
            return
        await self._memories.cancel_proposal(self._owner, session_id, row.id)

    # Alias explícito para cancelar una propuesta (create o correct) sin
    # dejar exclusión, liberando la reserva. Usado por la CLI de corrección.
    cancel_proposal = cancel

    # ------------------------------------------------------------------
    # Inventario y resolución (para "¿qué recuerdas de mí?" y ambigüedad)
    # ------------------------------------------------------------------

    async def inventory(self) -> list["InventoryEntry"]:
        """Inventario seguro por categoría: conteos y títulos NO sensibles;
        lo private/highly_sensitive solo cuenta, sin título."""
        rows = await self._memories.list_active(self._owner)
        by_cat: dict[str, InventoryEntry] = {}
        for row in rows:
            entry = by_cat.setdefault(
                row.category_general,
                InventoryEntry(category=CategoryGeneral(row.category_general)),
            )
            titles = list(entry.titles)
            if Sensitivity(row.sensitivity) in AMBIENT_SENSITIVITIES:
                envelope = self._open(row)
                label = envelope.title or envelope.content
                titles.append(label[:80])
            by_cat[row.category_general] = InventoryEntry(
                category=entry.category, count=entry.count + 1,
                titles=tuple(titles),
            )
        return sorted(by_cat.values(), key=lambda e: e.category.value)

    async def resolve(
        self,
        subject: str,
        *,
        allowed: tuple[Sensitivity, ...],
        require_all_terms: bool = False,
        within_ids: tuple[str, ...] | None = None,
    ) -> list["MemoryCandidateRef"]:
        """Recuerdos activos que emparejan el asunto, dentro de las
        sensibilidades permitidas. Devuelve referencias seguras (id +
        row_version + etiqueta acorde a la puerta). Nunca elige por recencia.

        La puerta de sensibilidad va en SQL, ANTES del límite de 20 (el
        patrón de M1-A): filtrarla después dejaba que recuerdos prohibidos
        mejor ordenados ocuparan el cupo, de modo que un permitido que sí
        coincidía desaparecía o dos permitidos parecían uno. Orden, límite y
        etiquetas no cambian; la comprobación de abajo queda como defensa.

        `require_all_terms` (M2-D, para las referencias de una relación):
        solo cuentan los recuerdos que contienen TODOS los términos del
        asunto, también en SQL y antes del límite. Sin él, basta uno (la
        conducta de siempre para mostrar, corregir y olvidar).

        `within_ids` (M2-D2, elección por palabra en una aclaración): solo
        entre esos recuerdos, también en SQL y antes del límite. Una tupla
        vacía no devuelve nada."""
        terms = self._term_hmacs(subject)
        if not terms:
            return []
        if within_ids is not None and not within_ids:
            return []
        rows = await self._memories.find_active_by_terms(
            self._owner, terms, limit=20,
            sensitivities=tuple(s.value for s in allowed),
            min_distinct_terms=len(terms) if require_all_terms else None,
            ids=within_ids,
        )
        refs: list[MemoryCandidateRef] = []
        for row in rows:
            sensitivity = Sensitivity(row.sensitivity)
            if sensitivity not in allowed:
                continue
            if sensitivity in AMBIENT_SENSITIVITIES:
                label = self._open(row).content[:80]
            else:
                label = f"(recuerdo de {row.category_general})"
            refs.append(
                MemoryCandidateRef(
                    id=row.id, row_version=row.row_version,
                    memory_class=MemoryClass(row.class_),
                    category_general=CategoryGeneral(row.category_general),
                    sensitivity=sensitivity, label=label,
                )
            )
        return refs

    # ------------------------------------------------------------------
    # Selecciones pendientes (resolución/corrección/olvido conversacional)
    # ------------------------------------------------------------------

    async def get_selection(self, session_id: str):
        if self._selections is None:
            return None
        return await self._selections.get_active(
            self._owner, session_id, self._clock()
        )

    async def cancel_selection(self, session_id: str) -> None:
        if self._selections is None:
            return
        # Borra la selección y libera su reserva por token, atómico.
        await self._selections.delete_with_release(self._owner, session_id)

    async def create_selection(
        self,
        session_id: str,
        operation: str,
        candidate_refs: list["MemoryCandidateRef"],
        *,
        stage: str,
        chosen_id: str | None = None,
        chosen_version: int | None = None,
    ) -> bool:
        assert self._selections is not None
        from asuna.storage.repos.memory_selections import SelectionCandidate

        now = self._clock()
        candidates = tuple(
            SelectionCandidate(id=r.id, version=r.row_version)
            for r in candidate_refs
        )
        return await self._selections.create_with_reservation(
            self._reservations,
            selection_id=uuid.uuid4().hex,
            owner_id=self._owner,
            session_id=session_id,
            operation=operation,
            stage=stage,
            candidates=candidates,
            chosen_id=chosen_id,
            chosen_version=chosen_version,
            now=now,
            expires_at=now + self._ttl,
        )

    async def select_candidate(
        self,
        session_id: str,
        selection_id: str,
        selection_version: int,
        candidate_id: str,
        candidate_version: int,
        next_stage: str,
    ) -> str:
        """Elige un candidato de una lista numerada validando de forma atómica
        la selección (id + versión + vigente) y el candidato (id + versión +
        activo), y avanzando la MISMA selección a `next_stage` con
        chosen_id/chosen_version. Devuelve 'ok' | 'selection_gone' |
        'selection_changed' | 'candidate_gone' | 'candidate_changed'. Ningún
        resultado distinto de 'ok' muta nada (no hay leer→cancelar→recrear)."""
        assert self._selections is not None
        return await self._selections.select_candidate(
            self._owner, session_id, selection_id, selection_version,
            candidate_id, candidate_version, next_stage, self._clock(),
        )

    async def advance_selection(
        self, session_id: str, expected_version: int, updates: dict
    ) -> bool:
        assert self._selections is not None
        return await self._selections.advance(
            self._owner, session_id, expected_version, updates
        )

    async def verify_target(
        self, memory_id: str, expected_version: int
    ) -> str:
        """'ok' | 'changed' | 'gone' para un target elegido."""
        row = await self._memories.get(self._owner, memory_id)
        if row is None or row.status != "active":
            return "gone"
        if row.row_version != expected_version:
            return "changed"
        return "ok"

    async def sensitivity_of(self, memory_id: str) -> Sensitivity | None:
        row = await self._memories.get(self._owner, memory_id)
        return None if row is None else Sensitivity(row.sensitivity)

    async def build_correction_from_selection(
        self,
        session_id: str,
        selection_id: str,
        selection_version: int,
        target_id: str,
        target_version: int,
        new_content: str,
    ) -> MemoryProposalOutcome:
        """Valida el contenido nuevo y convierte la selección en una propuesta
        de corrección (consume la selección VIGENTE, re-liga su reserva). La
        confirmación posterior reutiliza el flujo de propuestas."""
        now = self._clock()
        target = await self._memories.get(self._owner, target_id)
        if target is None or target.status != "active":
            raise MemoryNotFoundError("El recuerdo ya no existe.")
        content = normalize_content(new_content)
        if contains_secret_material(content, ()):
            raise CredentialInMemoryError("Eso parece una credencial; no lo guardo.")
        target_class = MemoryClass(target.class_)
        category, sensitivity = classify(content, target_class)
        canonical = self._canonical_hmac(target_class, content)
        if await self._memories.dedup_exists(
            self._owner, target_class.value, canonical
        ):
            raise DuplicateMemoryError("Ya recuerdo algo igual en esa clase.")
        stage = (
            "awaiting_confirmation"
            if sensitivity in AMBIENT_SENSITIVITIES
            else "awaiting_first"
        )
        proposal_id = uuid.uuid4().hex
        envelope = MemoryEnvelope(
            memory_id=proposal_id, owner_id=self._owner,
            memory_class=target_class, sensitivity=sensitivity,
            provenance_kind=ProvenanceKind.CORRECTION,
            provenance_at=now.date().isoformat(), content=content,
        )
        row = MemoryRow(
            id=proposal_id, owner_id=self._owner, status="proposed",
            **{"class": target.class_}, sensitivity=sensitivity.value,
            confirmation_stage=stage, proposal_kind=ProposalKind.CORRECT.value,
            target_id=target_id, target_version=target_version,
            content_ciphertext=self._envelope.seal(envelope),
            canonical_hmac=canonical, category_general=category.value,
            created_at=now, updated_at=now, expires_at=now + self._ttl,
            session_id=session_id,
            idempotency_key=f"mem:{self._owner}:{proposal_id}",
        )
        result = await self._memories.insert_correction_proposal_consuming_selection(
            self._owner, session_id, selection_id, selection_version, now, row,
            self._term_hmacs(content),
        )
        if result != "ok":
            # Selección ausente/expirada/cambiada, o la reserva ya no es la de
            # esta selección (carrera ABA): no se creó ninguna propuesta y no
            # se tocó ninguna reserva ajena.
            raise MemoryConflictError(
                "Esa corrección ya no es válida (la selección cambió o "
                "expiró); no toqué nada."
            )
        return self._outcome(
            row, envelope, category, sensitivity,
            reinforced=stage != "awaiting_confirmation", operation="Corregir",
        )

    # ------------------------------------------------------------------
    # Olvido (borrado físico + auditoría + corte de contexto)
    # ------------------------------------------------------------------

    async def forget(
        self,
        memory_id: str,
        expected_version: int,
        session_id: str | None = None,
        released_sessions: list[str] | None = None,
    ) -> MemoryEvidence:
        """Olvida un recuerdo activo condicionado a id + `expected_version`: una
        referencia destructiva vieja no borra un recuerdo corregido a otra
        versión. Con `session_id`, la selección pendiente y su reserva se
        consumen en la MISMA transacción del borrado (nunca queda olvidado +
        selección viva). Version obsoleta → MemoryConflictError, sin mutar.
        `released_sessions` recibe las sesiones cuya propuesta de corrección
        cayó con el olvido."""
        now = self._clock()
        row = await self._memories.get(self._owner, memory_id)
        if row is None or row.status != "active":
            raise MemoryNotFoundError("Ese recuerdo ya no existe.")
        done = await self._memories.forget_one(
            self._owner, memory_id, row.category_general, now,
            expected_version=expected_version, session_id=session_id,
            link_endpoint=self._link_endpoint(memory_id),
            released_sessions=released_sessions,
        )
        if not done:
            raise MemoryConflictError("Ese recuerdo cambió; no lo olvidé.")
        return MemoryEvidence(
            action_kind=MemoryActionKind.MEMORY_FORGOTTEN,
            action_id=memory_id,
            status="ok",
            occurred_at=now,
        )

    async def forget_by_id(
        self, memory_id: str, session_id: str | None = None
    ) -> MemoryEvidence:
        """Olvida un recuerdo resolviendo su versión actual y condicionando el
        borrado a ella (nunca hay un borrado sin versión). Si cambia entre
        resolver y borrar → MemoryConflictError."""
        row = await self._memories.get(self._owner, memory_id)
        if row is None or row.status != "active":
            raise MemoryNotFoundError("Ese recuerdo ya no existe.")
        return await self.forget(
            memory_id, row.row_version, session_id=session_id
        )

    async def view_if_version(
        self, memory_id: str, expected_version: int
    ) -> MemoryView | None:
        """Vista descifrada SOLO si el recuerdo sigue activo con la versión
        esperada. None si desapareció o cambió: revelar una versión vieja no
        expone la nueva; la interfaz exige empezar de nuevo."""
        row = await self._memories.get_active_if_version(
            self._owner, memory_id, expected_version
        )
        if row is None:
            return None
        envelope = self._open(row)
        return MemoryView(
            id=row.id,
            content=envelope.content,
            memory_class=MemoryClass(row.class_),
            sensitivity=Sensitivity(row.sensitivity),
            category_general=CategoryGeneral(row.category_general),
            title=envelope.title,
            date=row.created_at.date().isoformat(),
            review_due=(
                row.review_due_at.date().isoformat()
                if row.review_due_at is not None
                else None
            ),
        )

    async def summaries(
        self,
        label_sensitivities: frozenset[Sensitivity] = frozenset(
            AMBIENT_SENSITIVITIES
        ),
    ) -> list["MemorySummary"]:
        """Resumen por recuerdo: id, clase, categoría, sensibilidad y etiqueta.
        La etiqueta (inicio del contenido) SOLO se produce para las
        sensibilidades incluidas en `label_sensitivities`; para las demás el
        sobre NO SE ABRE (cero descifrado transitorio) y la etiqueta queda
        "(privado)". El default conserva la conducta actual (everyday+personal:
        CLI y conversación intactas). Los metadatos seguros (id, versión,
        clase, categoría, sensibilidad, fecha, review_due) se entregan
        siempre."""
        rows = await self._memories.list_active(self._owner)
        return [self._summary_de(row, label_sensitivities) for row in rows]

    def _summary_de(
        self, row: MemoryRow, label_sensitivities: frozenset[Sensitivity]
    ) -> "MemorySummary":
        """Resumen de UNA fila: abre el sobre solo si su sensibilidad es
        etiquetable; lo demás son metadatos seguros."""
        sensitivity = Sensitivity(row.sensitivity)
        label = (
            self._open(row).content[:80]
            if sensitivity in label_sensitivities
            else "(privado)"
        )
        return MemorySummary(
            id=row.id, memory_class=MemoryClass(row.class_),
            category_general=CategoryGeneral(row.category_general),
            sensitivity=sensitivity, label=label,
            review_due=(
                row.review_due_at.date().isoformat()
                if row.review_due_at else None
            ),
            row_version=row.row_version,
            date=row.created_at.date().isoformat(),
        )

    async def summaries_page(
        self,
        *,
        limit: int,
        after: MemoriaKeyset | None = None,
        label_sensitivities: frozenset[Sensitivity] = frozenset(
            AMBIENT_SENSITIVITIES
        ),
    ) -> "MemorySummariesPage":
        """Página del inventario ACTIVO (consolidación pre-voz): consulta
        acotada por keyset en el repositorio y descifrado SOLO de las filas de
        la página con sensibilidad etiquetable. Entrega además los conteos por
        categoría (SQL, sin descifrar) para anunciar «visibles / total»."""
        rows, siguiente = await self._memories.list_active_page(
            self._owner, limit=limit, after=after
        )
        conteos = await self._memories.count_active_by_category(self._owner)
        return MemorySummariesPage(
            items=tuple(
                self._summary_de(row, label_sensitivities) for row in rows
            ),
            siguiente=siguiente,
            conteos=conteos,
            total=sum(conteos.values()),
        )

    async def has_reserved_interaction(self, session_id: str) -> bool:
        """Consulta toda reserva viva, no solo propuestas con tarjeta Desktop.

        Incluye selección, aclaración y enlaces; no descifra ni consume nada.
        Es una lectura puntual, no un candado frente a otros procesos.
        """
        return await self._reservations.active_domain(
            self._owner, session_id, self._clock()
        ) is not None

    async def pending_ref(
        self, session_id: str
    ) -> tuple[str, int, str, tuple[str, ...], bool] | None:
        """Referencia versionada de la propuesta viva de la sesión, para la
        tarjeta de confirmación de la interfaz: (action_id, row_version,
        'create'|'correct', líneas de vista previa, reforzada). None si no hay."""
        row = await self._pending(session_id)
        if row is None:
            return None
        envelope = self._open(row)
        outcome = self._outcome(
            row, envelope,
            CategoryGeneral(row.category_general),
            Sensitivity(row.sensitivity),
            reinforced=row.confirmation_stage != "awaiting_confirmation",
            operation="Corregir" if row.proposal_kind == "correct" else "Crear",
            stage_override=(
                "reinforced_preview"
                if row.confirmation_stage == "awaiting_reinforced"
                else "preview"
            ),
        )
        kind = "correct" if row.proposal_kind == "correct" else "create"
        return (row.id, row.row_version, kind, outcome.preview_lines, outcome.reinforced)

    async def pending_view(self, session_id: str) -> "MemoryProposalView | None":
        """La propuesta viva de la sesión con su contenido por separado, para
        una interfaz que no enseña las líneas de la vista previa."""
        row = await self._pending(session_id)
        if row is None:
            return None
        outcome = await self.pending_outcome(session_id)
        if outcome is None or outcome.action_id != row.id:
            return None  # caducó o cambió entre las dos lecturas
        return MemoryProposalView(
            action_id=row.id,
            row_version=row.row_version,
            kind="correct" if row.proposal_kind == "correct" else "create",
            content=self._open(row).content,
            memory_class=MemoryClass(row.class_),
            sensitivity=Sensitivity(row.sensitivity),
            last_step=row.confirmation_stage == "awaiting_reinforced",
            preview_lines=outcome.preview_lines,
        )

    async def show(self, prefix: str, reveal_sensitive: bool) -> MemoryView:
        row = await self._resolve_prefix(prefix)
        if (
            Sensitivity(row.sensitivity) not in AMBIENT_SENSITIVITIES
            and not reveal_sensitive
        ):
            raise MemoryError(
                "Es un recuerdo sensible; confírmalo con --si para verlo."
            )
        return await self._view(row.id)

    async def forget_by_prefix(self, prefix: str) -> MemoryEvidence:
        row = await self._resolve_prefix(prefix)
        return await self.forget(row.id, row.row_version)

    async def _resolve_prefix(self, prefix: str) -> MemoryRow:
        rows = await self._memories.list_active(self._owner)
        matches = [r for r in rows if r.id.startswith(prefix)]
        if len(matches) != 1:
            raise MemoryNotFoundError(
                f"Identificador ambiguo o inexistente: {prefix!r} "
                f"({len(matches)} coincidencias)."
            )
        return matches[0]

    async def preview_category(self, category: CategoryGeneral) -> int:
        return await self._memories.count_active_where(
            self._owner, category_general=category.value
        )

    async def forget_category(self, category: CategoryGeneral) -> int:
        now = self._clock()
        return await self._memories.forget_where(
            self._owner, now, "category_forgotten",
            category_general=category.value, audit_category=category.value,
            link_endpoint_of=self._link_endpoint,
        )

    async def preview_period(
        self, start_utc: datetime, end_utc: datetime
    ) -> int:
        return await self._memories.count_active_where(
            self._owner, start_utc=start_utc, end_utc=end_utc
        )

    async def forget_period(
        self, start_utc: datetime, end_utc: datetime
    ) -> int:
        now = self._clock()
        return await self._memories.forget_where(
            self._owner, now, "period_forgotten",
            start_utc=start_utc, end_utc=end_utc,
            link_endpoint_of=self._link_endpoint,
        )

    # ------------------------------------------------------------------
    # Internos
    # ------------------------------------------------------------------

    def _link_endpoint(self, memory_id: str) -> bytes:
        """Digest keyed del recuerdo como extremo de enlace (M2-B1): con él
        el olvido retira sus enlaces en la misma transacción."""
        return link_endpoint_digest(self._digest, self._owner, memory_id)

    def _open(self, row: MemoryRow) -> MemoryEnvelope:
        return self._envelope.open(
            row.content_ciphertext,
            expected_memory_id=row.id,
            expected_owner=row.owner_id,
            expected_class=MemoryClass(row.class_),
            expected_sensitivity=Sensitivity(row.sensitivity),
        )

    def _reseal_for_target(
        self, envelope: MemoryEnvelope, target_id: str
    ) -> bytes:
        # El sobre del target debe ligarse al id del target, no al de la
        # propuesta (el ligado tipo-AAD verifica memory_id).
        resealed = envelope.model_copy(update={"memory_id": target_id})
        return self._envelope.seal(resealed)

    async def _view(self, memory_id: str) -> MemoryView:
        row = await self._memories.get(self._owner, memory_id)
        if row is None:
            raise MemoryNotFoundError("El recuerdo no existe.")
        envelope = self._open(row)
        return MemoryView(
            id=row.id,
            content=envelope.content,
            memory_class=MemoryClass(row.class_),
            sensitivity=Sensitivity(row.sensitivity),
            category_general=CategoryGeneral(row.category_general),
            title=envelope.title,
            date=row.created_at.date().isoformat(),
            review_due=(
                row.review_due_at.date().isoformat()
                if row.review_due_at is not None
                else None
            ),
        )

    def _outcome(
        self,
        row: MemoryRow,
        envelope: MemoryEnvelope,
        category: CategoryGeneral,
        sensitivity: Sensitivity,
        *,
        reinforced: bool,
        operation: str = "Crear",
        stage_override: str | None = None,
    ) -> MemoryProposalOutcome:
        lines = [
            f"Operación: {operation} recuerdo",
            f"Contenido: «{envelope.content}»",
            f"Tipo: {_CLASS_LABEL[MemoryClass(row.class_)]}",
            f"Sensibilidad: {sensitivity.value} ({category.value})",
            "Se guardará cifrado; solo tú podrás consultarlo.",
        ]
        if sensitivity is Sensitivity.HIGHLY_SENSITIVE:
            lines.append(
                "Es un dato especialmente sensible: te lo recordaré para "
                "revisarlo cada tanto."
            )
        stage: Literal["preview", "reinforced_preview"] = (
            stage_override or ("reinforced_preview" if reinforced and
                               row.confirmation_stage == "awaiting_reinforced"
                               else "preview")
        )  # type: ignore[assignment]
        return MemoryProposalOutcome(
            stage=stage,
            preview_lines=tuple(lines),
            action_id=row.id,
            reinforced=reinforced,
        )
