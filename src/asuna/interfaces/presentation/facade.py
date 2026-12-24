"""PresentationFacade: la única superficie que la interfaz consume.

Traduce Queries/Commands a los servicios auditados y emite eventos. No accede a
SQLite, no inventa estado, no duplica reglas de dominio y no envía lexemas al
parser: los comandos llevan referencias versionadas y el núcleo valida de forma
atómica. La restauración NO se expone en el MVP (aplazada a MVP+1).
"""

from __future__ import annotations

import uuid
from collections import Counter
from collections.abc import Callable
import asyncio
import logging
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from asuna.core.memory.models import (
    AMBIENT_SENSITIVITIES,
    CredentialInMemoryError,
    InvalidMemoryContentError,
    MemoryConflictError,
    MemoryError,
    MemoryNotFoundError,
    ProposalRateLimitedError,
    Sensitivity,
)
from asuna.core.memory.models import (
    # Alias: el homónimo de recordatorios (importado abajo) lo sombrearía.
    PendingProposalExistsError as MemoryPendingProposalExistsError,
)
from asuna.core.reminders.models import (
    DeliveryOutcome,
    RecurrenceKind,
    ReminderError,
    ReminderNotFoundError,
    StructuredReminderInput,
)
from asuna.core.reminders.service import (
    PendingProposalExistsError,
    ProposalIncompleteError,
    ProposalQuestion,
)
from asuna.core import limit_notices
from asuna.core.scope_guard import ScopeCategory
from asuna.interfaces.presentation.dtos import (
    BudgetDTO,
    ChatReplyDTO,
    PresenceDTO,
    dto_de_presencia,
    ConfirmCardDTO,
    MemoryCorrectionResult,
    MemoryDetailDTO,
    MemoryDisclosureProfile,
    MemoriaCursorDTO,
    MemoryGroupDTO,
    MemoryInventoryPageDTO,
    MemoryProposalDTO,
    MemoryRowDTO,
    PendingActionResult,
    ProviderStatusDTO,
    RevealResult,
    ReminderCardDTO,
    ReminderPreviewDTO,
    ReminderEditorContextDTO,
    ReminderQuestionDTO,
    ReminderQuestionKind,
    ReminderRecurrenceKind,
    RecordatorioCursorDTO,
    RemindersBoardDTO,
    RemindersBoardPageDTO,
    SessionListItemDTO,
    StatusDTO,
    StructuredReminderDraft,
    ThreadDTO,
    ThreadTurnDTO,
    TodayDTO,
)
from asuna.interfaces.presentation.events import EventBus, EventKind
from asuna.interfaces.presentation.refs import (
    CandidateRef,
    PendingActionRef,
    ReminderRef,
)
from asuna.interfaces.presentation.results import CommandStatus
from asuna.interfaces.presentation.runtime import (
    AvisosBackend,
    AvisosEstado,
    StatusCompleteness,
    VigilanciaEstado,
)
from asuna.llm.providers.base import (
    LLMAuthenticationError,
    LLMConnectionError,
    LLMInvalidResponseError,
    LLMProviderError,
    LLMRateLimitError,
    LLMSpendLimitError,
    LLMTimeoutError,
)
from asuna.interfaces.presentation.dtos import TAMANO_PAGINA
from asuna.storage.repos.memories import MemoriaKeyset
from asuna.storage.repos.reminders import RecordatorioKeyset
from asuna.storage.timefmt import from_utc_iso, to_utc_iso, utc_now

logger = logging.getLogger(__name__)

_MESES = (
    "enero", "febrero", "marzo", "abril", "mayo", "junio", "julio",
    "agosto", "septiembre", "octubre", "noviembre", "diciembre",
)
_REFUSED = (ScopeCategory.UNAVAILABLE_ACCESS, ScopeCategory.WORK_DELIVERABLE)

# Pseudo-sesión ESTABLE y aislada de la superficie de Memoria Desktop: sus
# propuestas/confirmaciones jamás contaminan un hilo de Conversación (la
# reserva global es por (owner, session) y esta sesión es propia).
MEMORY_UI_SESSION = "memoria-ui"

# Etiquetas que el perfil Desktop solicita al servicio: SOLO everyday (para
# personal/private/highly_sensitive el sobre ni siquiera se abre).
_DESKTOP_LABELS = frozenset({Sensitivity.EVERYDAY})

# Estados en los que el núcleo permite actuar sobre un recordatorio (espejo
# EXACTO de las precondiciones de complete/cancel/edit del ReminderService).
_ACTIONABLE_STATES = ("scheduled", "delivered")

# Confirmaciones de memoria que el núcleo resolvió consumiendo la propuesta
# SIN guardar ni corregir nada: ya había otro recuerdo igual, o el recuerdo a
# corregir se olvidó o cambió de versión antes de confirmar.
_CONSUMED_WITHOUT_CHANGE = {
    "duplicate": CommandStatus.DUPLICATE,
    "target_gone": CommandStatus.GONE,
    "target_changed": CommandStatus.OBSOLETE,
}

# Traducción del motivo de dominio (ProposalQuestion) a un motivo de PRESENTACIÓN
# + texto sereno. El enum de dominio NUNCA cruza a Desktop.
_REMINDER_QUESTION_TEXTS: dict[ReminderQuestionKind, str] = {
    ReminderQuestionKind.NEEDS_CONTENT: "Dime qué te recuerdo.",
    ReminderQuestionKind.NEEDS_DATE: "¿Para qué día lo quieres?",
    ReminderQuestionKind.NEEDS_TIME: "¿A qué hora te aviso?",
    ReminderQuestionKind.NEEDS_MERIDIEM: "¿De la mañana o de la noche?",
    ReminderQuestionKind.PAST_DATETIME: (
        "Esa fecha y hora ya pasaron; elige un momento futuro."
    ),
    ReminderQuestionKind.DST_NONEXISTENT: (
        "Esa hora no existirá ese día por el cambio de horario; elige otra."
    ),
    ReminderQuestionKind.DST_AMBIGUOUS: (
        "Esa hora ocurrirá dos veces ese día; mejor elige otra."
    ),
}

# Traducción de los marcadores internos que `session_state` guarda en lugar del
# contenido de un flujo de memoria (decisión 7 de C6): la interfaz muestra una
# frase serena y sin datos en lugar de la sintaxis interna. El contenido real
# vive cifrado en `memories`; jamás en el hilo.
#
# Mapeo EXPLÍCITO y CERRADO de los marcadores EXACTOS del núcleo. NO hay
# heurística de prefijo: un texto legítimo que solo se PARECE a un marcador
# (mismo prefijo, cadena distinta) jamás se traduce ni se oculta. Un test de
# deriva (que importa los marcadores del núcleo) garantiza que esta tabla los
# cubra todos; agregar uno nuevo en el núcleo sin actualizar aquí ROMPE ese
# test —única vía por la que aparecería un marcador desconocido—. Ver la
# limitación documentada en `test_presentation_facade.TestThread`.
_SUGGESTION_MARKER = "[operación de memoria: propuesta sugerida mostrada]"
_MARKER_TEXTS: dict[str, str] = {
    "[operación de memoria: solicitud del usuario]": "Te pedí que recordaras algo.",
    "[operación de memoria: recuerdo guardado]": (
        "Listo, guardaré eso para recordarlo después."
    ),
    "[operación de memoria: recuerdo corregido]": (
        "Hecho, actualicé ese recuerdo."
    ),
    "[operación de memoria: recuerdo olvidado]": "Listo, lo olvidé.",
    "[operación de memoria: interacción]": "Me ocupé de eso en tu memoria.",
    _SUGGESTION_MARKER: "Te propuse guardar algo.",
}


def _humanize_turn(rol: str, content: str) -> str:
    """Traduce SOLO los marcadores internos EXACTOS y conocidos del núcleo a
    texto sereno. Todo lo demás —incluido texto legítimo que se parezca a un
    marcador— se muestra TAL CUAL: no se inventa interpretación ni se altera ni
    se oculta. Esta función nunca registra el contenido del turno."""
    # 1. Marcador interno exacto y conocido (mapeo cerrado).
    exact = _MARKER_TEXTS.get(content)
    if exact is not None:
        return exact
    # 2. Único caso posicional conocido: el núcleo anexa el marcador de propuesta
    #    DESPUÉS del texto normal seguro (siempre en un turno assistant).
    #    Coincidencia EXACTA del marcador como sufijo; el texto normal previo se
    #    conserva intacto (jamás se oculta contenido legítimo).
    suffix = "\n\n" + _SUGGESTION_MARKER
    if rol == "assistant" and content.endswith(suffix):
        return content[: -len(suffix)] + "\n\n" + _MARKER_TEXTS[_SUGGESTION_MARKER]
    # 3. Cualquier otra cosa es texto legítimo de la conversación: TAL CUAL.
    return content


# Vigencia del contexto temporal del editor. Corta: cerca de la medianoche o
# de un cambio de franja, un contexto viejo haría que las ayudas (días
# pasados, chips) mintieran. Al vencer se refresca; si el refresco falla, la
# vista degrada a neutro en vez de inventar un «ahora».
VIGENCIA_CONTEXTO_EDITOR = timedelta(seconds=60)


def _draft_to_input(draft: StructuredReminderDraft) -> StructuredReminderInput:
    """Traduce el borrador de PRESENTACIÓN al input de DOMINIO (los enums
    comparten valores). El dominio valida por tipo; la fachada no adivina."""
    return StructuredReminderInput(
        content=draft.contenido,
        kind=RecurrenceKind(draft.recurrencia.value),
        date_local=draft.fecha,
        time_local=draft.hora,
        days_of_week=draft.dias_semana,
        day_of_month=draft.dia_mes,
        interval_seconds=(
            draft.intervalo_min * 60 if draft.intervalo_min is not None else None
        ),
    )


def _question_dto(question: ProposalQuestion) -> ReminderQuestionDTO:
    """Traduce el motivo de dominio a un motivo de presentación + texto sereno.
    El enum de dominio jamás cruza a Desktop."""
    kind = ReminderQuestionKind(question.value)
    return ReminderQuestionDTO(motivo=kind, texto=_REMINDER_QUESTION_TEXTS[kind])


from asuna.documents.models import PdfError
from asuna.interfaces.presentation.study_dtos import (
    StudySpaceDTO, StudyDocumentDTO, StudyPageDTO, space_dto, document_dto, page_dto,
)
from asuna.interfaces.presentation.dtos import DocumentStatusDTO


class PresentationFacade:
    def __init__(
        self,
        *,
        provider_name: str,
        conversation,
        session,
        budget,
        memory_service=None,
        reminder_service=None,
        document_service=None,
        routine_service=None,
        notion_service=None,
        local_notes_service=None,
        notes_worker=None,
        agenda_service=None,
        hands_service=None,
        owner_display: str = "el usuario",
        timezone_name: str = "America/Mexico_City",
        clock: Callable[[], datetime] | None = None,
        events: EventBus | None = None,
        runtime_source=None,  # noqa: ANN001 - RuntimeStatusSource | None
    ) -> None:
        self._provider_name = provider_name
        self._conversation = conversation
        self._session = session
        self._budget = budget
        self._memory = memory_service
        self._reminder = reminder_service
        self._documents = document_service
        self._routine = routine_service
        self._notion = notion_service
        self._local_notes = local_notes_service
        self._notes_worker = notes_worker
        self._agenda = agenda_service
        self._owner_display = owner_display
        self._zone = ZoneInfo(timezone_name)
        self._clock = clock if clock is not None else utc_now
        self._events = events if events is not None else EventBus()
        # Puerto tipado del runtime Desktop (C9): la fachada TRANSPORTA sus
        # valores; una fuente ausente produce «desconocido» (fail-closed).
        self._runtime = runtime_source
        # Cierre en curso: bloquea nuevos Commands (paso 1 del cierre, C4).
        self._closing = False
        self._session_operations: set[str] = set()
        self._session_sends: dict[str, int] = {}
        self._deleted_sessions: set[str] = set()
        self._uncertain_sessions: set[str] = set()
        # Disponibilidad de la nube DERIVADA de la última interacción real;
        # jamás una sonda oculta a OpenAI.
        self._availability = "desconocida"
        # Manos: el servicio notifica en el hilo del bucle; el bus reenvía
        # solo el id de la tarea (sin contenido).
        self._hands = hands_service
        if hands_service is not None:
            hands_service.subscribe(
                lambda task_id: self._events.emit(EventKind.HANDS_TASK_CHANGED, task_id))

    @classmethod
    def from_app(
        cls, app, events: EventBus | None = None, runtime_source=None
    ) -> "PresentationFacade":  # noqa: ANN001
        # `events` DEBE propagarse al constructor: así la fachada, el puente del
        # scheduler y los controladores Desktop comparten EXACTAMENTE el mismo bus
        # (antes se ignoraba y cada fachada creaba el suyo, sin reactividad real).
        return cls(
            provider_name=app.provider.name,
            conversation=app.conversation,
            session=app.session,
            budget=app.budget,
            memory_service=app.memory_service,
            reminder_service=app.reminder_service,
            document_service=getattr(app, "document_service", None),
            routine_service=getattr(app, "routine_service", None),
            notion_service=getattr(app, "notion_service", None),
            local_notes_service=getattr(app, "local_notes_service", None),
            notes_worker=getattr(app, "notes_worker", None),
            agenda_service=getattr(app, "agenda_service", None),
            hands_service=getattr(app, "hands_service", None),
            owner_display=app.settings.identity.owner_id.capitalize(),
            timezone_name=app.settings.timezone,
            events=events,
            runtime_source=runtime_source,
        )

    @property
    def events(self) -> EventBus:
        return self._events

    def begin_closing(self) -> None:
        """Bloquea nuevos Commands (paso 1 del cierre coordinado)."""
        self._closing = True

    def purge_sensitive(self) -> None:
        """Purga DTOs sensibles efímeros (paso 2 del cierre). La fachada no
        cachea revelados: son efímeros por construcción. Hook del contrato."""
        return None

    # ------------------------------------------------------------------
    # Queries de solo lectura
    # ------------------------------------------------------------------

    async def get_budget(self) -> BudgetDTO:
        snap = await self._budget.snapshot(self._clock())
        return BudgetDTO(
            estado=snap.status.value,
            dia=snap.day,
            mes=snap.month,
            gastado_dia_mxn=str(snap.daily_spent_mxn),
            limite_dia_mxn=str(snap.daily_limit_mxn),
            gastado_mes_mxn=str(snap.monthly_spent_mxn),
            limite_mes_mxn=str(snap.monthly_limit_mxn),
        )

    async def get_status(self) -> StatusDTO:
        """Lectura de estado para la superficie Estado (C9).

        - Proveedor: SEMÁNTICA HISTÓRICA (última señal real; jamás sonda).
        - Vigilancia/backend de avisos: TRANSPORTADOS del puerto tipado del
          lifecycle; fuente ausente o rota → «desconocido» (fail-closed).
        - Avisos: composición determinista backend + evidencia persistida.
        - Presupuesto ATÓMICO: si su lectura falla, falla la carga completa
          (el controlador conserva la última lectura buena); jamás un DTO
          parcial por presupuesto."""
        vigilancia = self._vigilancia_runtime()
        backend = self._avisos_backend_runtime()
        avisos, completitud = await self._componer_avisos(backend)
        return StatusDTO(
            proveedor=ProviderStatusDTO(
                proveedor=self._provider_label(),
                disponibilidad=self._availability,
            ),
            presupuesto=await self.get_budget(),
            # Cifrado protegido = clave maestra presente (memoria habilitada).
            cifrado_protegido=self._memory is not None,
            # DEPRECADO: la sonda loopback vive solo en Diagnóstico (C4);
            # C9 no muestra esta línea. Se conserva por compatibilidad.
            runtime_local="no_disponible",
            vigilancia=vigilancia,
            avisos=avisos,
            completitud=completitud,
            zona_horaria=str(self._zone),
            consultado_iso=self._clock().isoformat(),
        )

    def _vigilancia_runtime(self) -> VigilanciaEstado:
        """Transporta la vigilancia del puerto tipado; jamás la infiere."""
        if self._runtime is None:
            return VigilanciaEstado.DESCONOCIDA
        try:
            return self._runtime.vigilancia_estado()
        except Exception as error:  # noqa: BLE001 - fail-closed, solo el tipo
            logger.error(
                "Lectura de vigilancia falló (%s).", type(error).__name__
            )
            return VigilanciaEstado.DESCONOCIDA

    def _avisos_backend_runtime(self) -> AvisosBackend:
        """Transporta el backend demostrado por el lifecycle."""
        if self._runtime is None:
            return AvisosBackend.DESCONOCIDO
        try:
            return self._runtime.avisos_backend()
        except Exception as error:  # noqa: BLE001 - fail-closed, solo el tipo
            logger.error(
                "Lectura del backend de avisos falló (%s).",
                type(error).__name__,
            )
            return AvisosBackend.DESCONOCIDO

    async def _componer_avisos(
        self, backend: AvisosBackend
    ) -> "tuple[AvisosEstado, StatusCompleteness]":
        """Composición CERRADA de avisos (reglas vinculantes de C9):
        - backend desconocido → desconocidos, COMPLETO (estado normal);
        - configurado + sin eventos/último aceptado → preparados, COMPLETO;
        - configurado + último no aceptado → ultimo_intento_no_aceptado,
          COMPLETO;
        - configurado + consulta persistida fallida → desconocidos, PARCIAL;
        - configurado + servicio de recordatorios ausente → desconocidos,
          PARCIAL."""
        if backend is not AvisosBackend.CONFIGURADO:
            return AvisosEstado.DESCONOCIDOS, StatusCompleteness.COMPLETO
        if self._reminder is None:
            return AvisosEstado.DESCONOCIDOS, StatusCompleteness.PARCIAL
        try:
            outcome = await self._reminder.delivery_outcome()
        except Exception as error:  # noqa: BLE001 - fail-closed, solo el tipo
            logger.error(
                "Consulta del último aviso falló (%s).", type(error).__name__
            )
            return AvisosEstado.DESCONOCIDOS, StatusCompleteness.PARCIAL
        if outcome is DeliveryOutcome.NO_ACEPTADO:
            return (
                AvisosEstado.ULTIMO_INTENTO_NO_ACEPTADO,
                StatusCompleteness.COMPLETO,
            )
        return AvisosEstado.PREPARADOS, StatusCompleteness.COMPLETO

    async def list_sessions(
        self, active_id: str | None = None
    ) -> tuple[SessionListItemDTO, ...]:
        rows = await self._session.list_sessions()
        locals_ = [r.created_at.astimezone(self._zone) for r in rows]
        titles = [self._base_title(loc) for loc in locals_]
        counts = Counter(titles)
        out: list[SessionListItemDTO] = []
        for row, title in zip(rows, titles):
            # Desambiguar colisiones de minuto con un sufijo del id (estable).
            if counts[title] > 1:
                title = f"{title} · #{row.session_id[-4:]}"
            out.append(SessionListItemDTO(
                session_id=row.session_id,
                titulo=title,
                creada_iso=row.created_at.isoformat(),
                turnos=row.turn_count,
                activa=(row.session_id == active_id),
            ))
        return tuple(out)

    async def get_thread(self, session_id: str) -> ThreadDTO:
        """Historial REAL y persistido de una sesión: la ventana de últimos
        turnos que de verdad sobrevive en `session_state` (nunca se inventa ni
        se reconstruye lo que ya no está). La interfaz no toca SQLite ni el
        núcleo: recibe un DTO efímero y redactado. Una sesión inexistente
        devuelve un hilo vacío (resultado tipado y seguro). Los marcadores
        internos de los flujos de memoria se traducen a texto natural y sereno;
        el contenido sensible real permanece cifrado, jamás en el hilo."""
        snapshot = await self._session.load(session_id)
        turnos = tuple(
            ThreadTurnDTO(
                rol=turn.role,
                texto=_humanize_turn(turn.role, turn.content),
                hora_iso=turn.at.isoformat(),
            )
            for turn in snapshot.turns
        )
        return ThreadDTO(session_id=session_id, turnos=turnos)

    def _revision_line(self, review_due_iso: str | None) -> str | None:
        """Línea humana ya formateada («Revisar antes del 18 de octubre de
        2026»): Qt jamás interpreta ISO, zonas ni calendarios."""
        if not review_due_iso:
            return None
        try:
            d = datetime.strptime(review_due_iso, "%Y-%m-%d").date()
        except ValueError:
            return None  # metadato malformado: mejor ausencia que ISO crudo
        return (
            f"Revisar antes del {d.day} de {_MESES[d.month - 1]} de {d.year}"
        )

    async def get_memory_inventory(
        self,
        profile: MemoryDisclosureProfile = MemoryDisclosureProfile.AMBIENT,
    ) -> tuple[MemoryGroupDTO, ...]:
        """Inventario seguro por categoría, según el PERFIL de divulgación
        (tipo cerrado). AMBIENT conserva la conducta compartida actual
        (etiquetas everyday+personal). DESKTOP_SHARED es más discreto: solo
        everyday lleva etiqueta; personal/private/highly_sensitive llegan
        velados y su sobre NO se abre (divulgación mínima, R-2)."""
        if self._memory is None:
            return ()
        # FAIL-CLOSED: solo los dos perfiles reales; cualquier otro valor es un
        # error seguro (jamás un fallback ambiental que revele etiquetas).
        if profile is MemoryDisclosureProfile.DESKTOP_SHARED:
            summaries = await self._memory.summaries(
                label_sensitivities=_DESKTOP_LABELS
            )
            visible = _DESKTOP_LABELS
        elif profile is MemoryDisclosureProfile.AMBIENT:
            summaries = await self._memory.summaries()
            visible = frozenset(AMBIENT_SENSITIVITIES)
        else:
            raise ValueError("Perfil de divulgación desconocido.")
        groups: dict[str, list[MemoryRowDTO]] = {}
        for s in summaries:
            protegido = s.sensitivity not in visible
            groups.setdefault(s.category_general.value, []).append(
                MemoryRowDTO(
                    candidate=CandidateRef(
                        memory_id=s.id,
                        row_version=s.row_version,
                        sensitivity=s.sensitivity.value,
                        category=s.category_general.value,
                    ),
                    # Etiqueta vacía para lo protegido: jamás su contenido.
                    etiqueta="" if protegido else s.label,
                    protegido=protegido,
                    fecha_iso=s.date,
                    revision_line=self._revision_line(s.review_due),
                    clase=s.memory_class.value,
                )
            )
        return tuple(
            MemoryGroupDTO(categoria=cat, total=len(rows), filas=tuple(rows))
            for cat, rows in sorted(groups.items())
        )

    async def get_memory_inventory_page(
        self,
        profile: MemoryDisclosureProfile = MemoryDisclosureProfile.AMBIENT,
        cursor: MemoriaCursorDTO | None = None,
    ) -> MemoryInventoryPageDTO:
        """UNA página del inventario (consolidación pre-voz): consulta acotada
        en SQL (keyset, `TAMANO_PAGINA`), descifra SOLO los sobres etiquetables
        de la página y devuelve los grupos en el orden total (rango de
        categoría, `updated_at` DESC, `id`), los totales por categoría y el
        cursor de la siguiente página. Mismo perfil de divulgación y mismo
        velado que `get_memory_inventory`."""
        if self._memory is None:
            return MemoryInventoryPageDTO()
        if profile is MemoryDisclosureProfile.DESKTOP_SHARED:
            labels = _DESKTOP_LABELS
            visible = _DESKTOP_LABELS
        elif profile is MemoryDisclosureProfile.AMBIENT:
            labels = frozenset(AMBIENT_SENSITIVITIES)
            visible = frozenset(AMBIENT_SENSITIVITIES)
        else:
            raise ValueError("Perfil de divulgación desconocido.")
        after = None
        if cursor is not None:
            after = MemoriaKeyset(
                rango=cursor.rango,
                updated_at_iso=cursor.updated_at_iso,
                id=cursor.memory_id,
            )
        pagina = await self._memory.summaries_page(
            limit=TAMANO_PAGINA, after=after, label_sensitivities=labels
        )
        grupos: list[MemoryGroupDTO] = []
        actual: str | None = None
        filas: list[MemoryRowDTO] = []
        for s in pagina.items:
            cat = s.category_general.value
            if cat != actual:
                if actual is not None:
                    grupos.append(MemoryGroupDTO(
                        categoria=actual,
                        total=pagina.conteos.get(actual, len(filas)),
                        filas=tuple(filas),
                    ))
                actual, filas = cat, []
            protegido = s.sensitivity not in visible
            filas.append(MemoryRowDTO(
                candidate=CandidateRef(
                    memory_id=s.id,
                    row_version=s.row_version,
                    sensitivity=s.sensitivity.value,
                    category=cat,
                ),
                etiqueta="" if protegido else s.label,
                protegido=protegido,
                fecha_iso=s.date,
                revision_line=self._revision_line(s.review_due),
                clase=s.memory_class.value,
            ))
        if actual is not None:
            grupos.append(MemoryGroupDTO(
                categoria=actual,
                total=pagina.conteos.get(actual, len(filas)),
                filas=tuple(filas),
            ))
        siguiente = None
        if pagina.siguiente is not None:
            siguiente = MemoriaCursorDTO(
                rango=pagina.siguiente.rango,
                updated_at_iso=pagina.siguiente.updated_at_iso,
                memory_id=pagina.siguiente.id,
            )
        return MemoryInventoryPageDTO(
            grupos=tuple(grupos),
            totales=dict(pagina.conteos),
            total=pagina.total,
            cursor_siguiente=siguiente,
        )

    async def _cancel_memory_ui_shielded(self) -> asyncio.CancelledError | None:
        """Compensación protegida contra cancelación exterior: el cancel
        best-effort corre HASTA TERMINAR aunque nos cancelen (incluso varias
        veces seguidas). Devuelve la última `CancelledError` capturada para
        que el caller la propague DESPUÉS de la limpieza; jamás debe
        absorberse para devolver un resultado normal."""
        comp = asyncio.ensure_future(
            self.cancel_memory_ui_pending_best_effort()
        )
        captured: asyncio.CancelledError | None = None
        while not comp.done():
            try:
                await asyncio.shield(comp)
            except asyncio.CancelledError as exc:
                captured = exc  # la compensación termina igual
        return captured

    async def propose_memory_correction(
        self, ref: CandidateRef, texto: str, *, interrumpe: bool = True
    ) -> MemoryCorrectionResult:
        """Propone corregir un recuerdo a la versión EXACTA que el usuario vio
        (`ref.row_version`), en la pseudo-sesión aislada `memoria-ui`.
        Desenlaces CERRADOS y tipados; jamás `str(exception)` hacia Desktop.

        Integridad post-commit: la fase commit→tarjeta corre PROTEGIDA. Una
        propuesta creada jamás queda viva porque falló/se canceló la
        construcción o lectura de su tarjeta: se cancela compensatoriamente
        (sin exclusión) antes de devolver un resultado cerrado o de propagar la
        `CancelledError` AL FINAL. Una cancelación recibida MIENTRAS se
        compensa nunca interrumpe la limpieza ni se absorbe: la limpieza
        termina y la `CancelledError` se propaga después."""
        if self._closing or self._memory is None:
            return MemoryCorrectionResult(kind="unavailable")
        inner = asyncio.ensure_future(
            self._memory.propose_correction_if_version(
                MEMORY_UI_SESSION, ref.memory_id, ref.row_version, texto,
                **({} if interrumpe else {"interrupts": False}),
            )
        )
        external: asyncio.CancelledError | None = None
        while not inner.done():
            try:
                await asyncio.shield(inner)
            except asyncio.CancelledError as exc:
                external = exc
            except Exception:  # noqa: BLE001 - se lee de inner.exception()
                pass  # el shield re-lanza el error interno; inner ya terminó
        if inner.cancelled():
            # La transacción corre en el hilo de la Database y pudo llegar a
            # commit: compensa best-effort (no-op si nada se creó).
            await self._cancel_memory_ui_shielded()
            if external is not None:
                raise external
            raise asyncio.CancelledError()
        error = inner.exception()
        if error is not None:
            # En un fallo de propose NADA quedó creado (la transacción se
            # revierte entera): mapeo cerrado, sin compensación.
            if external is not None:
                raise external
            if isinstance(error, MemoryNotFoundError):
                return MemoryCorrectionResult(kind="gone")
            if isinstance(error, MemoryConflictError):
                return MemoryCorrectionResult(kind="stale")
            if isinstance(error, CredentialInMemoryError):
                return MemoryCorrectionResult(kind="credential_rejected")
            if isinstance(error, InvalidMemoryContentError):
                return MemoryCorrectionResult(kind="invalid_content")
            if isinstance(error, ProposalRateLimitedError):
                return MemoryCorrectionResult(kind="rate_limited")
            if isinstance(error, MemoryPendingProposalExistsError):
                return MemoryCorrectionResult(kind="pending_exists")
            logger.error(
                "Propuesta de corrección falló (%s).", type(error).__name__
            )
            return MemoryCorrectionResult(kind="unavailable")
        # Propuesta CREADA. Cancelación exterior antes de leer la tarjeta:
        # compensar y propagar al final.
        if external is not None:
            await self._cancel_memory_ui_shielded()
            raise external
        try:
            tarjeta = await self.get_pending_confirmation(MEMORY_UI_SESSION)
        except asyncio.CancelledError:
            await self._cancel_memory_ui_shielded()
            raise
        except Exception as err:  # noqa: BLE001 - lectura de tarjeta falló
            logger.error(
                "Lectura de la tarjeta falló (%s); propuesta cancelada.",
                type(err).__name__,
            )
            cancelled = await self._cancel_memory_ui_shielded()
            if cancelled is not None:
                raise cancelled
            return MemoryCorrectionResult(kind="unavailable")
        if tarjeta is None:
            # Expiró entre crear y leer: nada queda vivo; honesto.
            cancelled = await self._cancel_memory_ui_shielded()
            if cancelled is not None:
                raise cancelled
            return MemoryCorrectionResult(kind="stale")
        if (
            tarjeta.ref.capability_kind != "memory"
            or tarjeta.ref.session_id != MEMORY_UI_SESSION
        ):
            # Tarjeta inválida: jamás se entrega; la propuesta no queda viva.
            cancelled = await self._cancel_memory_ui_shielded()
            if cancelled is not None:
                raise cancelled
            return MemoryCorrectionResult(kind="unavailable")
        return MemoryCorrectionResult(kind="ok", tarjeta=tarjeta)

    async def cancel_memory_correction(self) -> str:
        """Cancelación EXPLÍCITA de la propuesta de corrección de `memoria-ui`
        (el «Cancelar» del usuario): SIN exclusión de 90 días y sin abrir el sobre
        (`MemoryService.cancel`). Resultado CERRADO — "ok" | "unavailable" —,
        no un best-effort silencioso: la interfaz jamás afirma una cancelación
        que no consta."""
        if self._closing or self._memory is None:
            return "unavailable"
        try:
            await self._memory.cancel(MEMORY_UI_SESSION)
        except Exception as error:  # noqa: BLE001 - resultado cerrado
            logger.error(
                "Cancelación explícita de memoria falló (%s).",
                type(error).__name__,
            )
            return "unavailable"
        return "ok"

    async def cancel_memory_ui_pending_best_effort(self) -> None:
        """Limpieza COMPENSATORIA de la propuesta pendiente de `memoria-ui`
        (propuesta huérfana por el ciclo de vida de la interfaz). Usa
        `MemoryService.cancel`: consulta SOLO metadatos, NO abre el sobre, NO
        deja exclusión de 90 días (el usuario no rechazó nada) y libera la reserva.
        Best-effort: un fallo se aísla y registra solo su tipo."""
        if self._memory is None:
            return
        try:
            await self._memory.cancel(MEMORY_UI_SESSION)
        except Exception as error:  # noqa: BLE001 - compensación best-effort
            logger.error(
                "Cancelación compensatoria de memoria falló (%s).",
                type(error).__name__,
            )

    async def get_pending_confirmation(
        self, session_id: str
    ) -> ConfirmCardDTO | None:
        if self._memory is not None:
            pm = await self._memory.pending_ref(session_id)
            if pm is not None:
                action_id, row_version, kind, lines, reinforced = pm
                return ConfirmCardDTO(
                    ref=PendingActionRef(
                        capability_kind="memory", session_id=session_id,
                        action_id=action_id, row_version=row_version,
                        action_kind=kind,
                    ),
                    lineas=tuple(lines),
                    reforzada=reinforced,
                )
        if self._reminder is not None:
            pr = await self._reminder.pending_ref(session_id)
            if pr is not None:
                action_id, row_version, lines = pr
                return ConfirmCardDTO(
                    ref=PendingActionRef(
                        capability_kind="reminder", session_id=session_id,
                        action_id=action_id, row_version=row_version,
                        action_kind="create",
                    ),
                    lineas=tuple(lines),
                )
        return None

    async def get_memory_proposal(self, session_id: str) -> MemoryProposalDTO | None:
        """La propuesta de recuerdo viva de la sesión, con su contenido aparte."""
        if self._memory is None:
            return None
        view = await self._memory.pending_view(session_id)
        if view is None:
            return None
        return MemoryProposalDTO(
            ref=PendingActionRef(
                capability_kind="memory", session_id=session_id,
                action_id=view.action_id, row_version=view.row_version,
                action_kind=view.kind,
            ),
            contenido=view.content, clase=view.memory_class.value,
            sensibilidad=view.sensitivity.value, ultimo_paso=view.last_step,
            lineas=view.preview_lines,
        )

    async def list_reminders_today(self) -> tuple[ReminderCardDTO, ...]:
        cards, _total = await self._today_cards()
        return cards

    async def _today_cards(self) -> tuple[tuple[ReminderCardDTO, ...], int]:
        """Tarjetas de HOY consultadas ACOTADAS en SQL (consolidación pre-voz:
        descifra solo las del día) y el conteo REAL del día."""
        if self._reminder is None:
            return (), 0
        now = self._clock()
        hoy = await self._reminder.list_reminders_today(now=now)
        return tuple(self._reminder_card(v, now) for v in hoy.items), hoy.total

    async def get_reminders_board(self) -> RemindersBoardDTO:
        """Tablero de Recordatorios en cuatro colecciones deterministas. La
        agrupación usa la zona horaria real; el historial se limita/ordena en
        SQL antes de descifrar (máx. 50) y `historial_total` es el conteo real.
        Un `claimed` vencido pertenece a PENDIENTES (nunca a Hoy/Próximos)."""
        if self._reminder is None:
            return RemindersBoardDTO()
        now = self._clock()
        today = now.astimezone(self._zone).date()
        pendientes: list[ReminderCardDTO] = []
        hoy: list[ReminderCardDTO] = []
        proximos: list[ReminderCardDTO] = []
        for v in await self._reminder.list_reminders(include_finished=False):
            card = self._reminder_card(v, now)
            nf = v.next_fire_utc
            if v.status == "delivered" or (nf is not None and nf <= now):
                # Entregado (one-shot, next_fire None) o vencido (incl. claimed
                # vencido): requiere atención → Pendientes.
                pendientes.append(card)
            elif nf is not None and nf.astimezone(self._zone).date() == today:
                hoy.append(card)
            else:
                proximos.append(card)
        historial = tuple(
            self._reminder_card(v, now)
            for v in await self._reminder.history_recent(limit=50)
        )
        return RemindersBoardDTO(
            pendientes=tuple(pendientes),
            hoy=tuple(hoy),
            proximos=tuple(proximos),
            historial=historial,
            historial_total=await self._reminder.history_total(),
        )

    async def get_reminders_board_page(
        self, cursor: RecordatorioCursorDTO | None = None
    ) -> RemindersBoardPageDTO:
        """UNA página del tablero activo (consolidación pre-voz): consulta
        acotada en SQL con la sección calculada por el almacenamiento a partir
        de un instante de REFERENCIA fijado para toda la secuencia (la primera
        página lo toma del reloj y lo escribe en el cursor; las siguientes lo
        heredan, así ninguna fila cambia de sección entre páginas). Descifra
        SOLO la página. El historial (50 + total) viaja con la primera."""
        if self._reminder is None:
            return RemindersBoardPageDTO(
                referencia_iso=to_utc_iso(self._clock())
            )
        if cursor is None:
            now = self._clock()
            after = None
        else:
            now = from_utc_iso(cursor.referencia_iso)
            after = RecordatorioKeyset(
                seccion=cursor.seccion, nf=cursor.nf, id=cursor.reminder_id
            )
        pagina = await self._reminder.list_active_page(
            now=now, limit=TAMANO_PAGINA, after=after
        )
        referencia = pagina.referencia
        pendientes: list[ReminderCardDTO] = []
        hoy: list[ReminderCardDTO] = []
        proximos: list[ReminderCardDTO] = []
        for v, seccion in pagina.items:
            card = self._reminder_card(v, referencia)
            if seccion == 0:
                pendientes.append(card)
            elif seccion == 1:
                hoy.append(card)
            else:
                proximos.append(card)
        siguiente = None
        if pagina.siguiente is not None:
            siguiente = RecordatorioCursorDTO(
                seccion=pagina.siguiente.seccion,
                nf=pagina.siguiente.nf,
                reminder_id=pagina.siguiente.id,
                referencia_iso=to_utc_iso(referencia),
            )
        historial: tuple[ReminderCardDTO, ...] = ()
        historial_total = 0
        if cursor is None:
            historial = tuple(
                self._reminder_card(v, referencia)
                for v in await self._reminder.history_recent(limit=50)
            )
            historial_total = await self._reminder.history_total()
        return RemindersBoardPageDTO(
            pendientes=tuple(pendientes),
            hoy=tuple(hoy),
            proximos=tuple(proximos),
            total_activos=pagina.total,
            totales=pagina.conteos,
            cursor_siguiente=siguiente,
            referencia_iso=to_utc_iso(referencia),
            historial=historial,
            historial_total=historial_total,
        )

    async def get_today(self, session_id: str | None = None) -> TodayDTO:
        proximos, n = await self._today_cards()  # n = conteo REAL del día
        confirmacion = (
            await self.get_pending_confirmation(session_id)
            if session_id is not None
            else None
        )
        # Corrección de lenguaje del usuario: nunca «nada agendado». La línea de
        # contexto en vacío NO repite el mensaje del bloque vacío.
        linea = (
            f"La {self._franja()} está tranquila."
            if n == 0
            else f"Tienes {n} recordatorio{'s' if n != 1 else ''} hoy."
        )
        routine_pending = False
        if self._routine is not None:
            day = await self._routine.snapshot(now=self._clock(), reminder_total=n)
            routine_pending = day.has_pending
            if routine_pending:
                linea = day.summary
        agenda_pending = False
        if self._agenda is not None:
            from asuna.agenda.models import AgendaError
            try:
                published = await self._agenda.snapshot(day=self._clock().astimezone(self._zone).date())
            except AgendaError:
                # The dedicated agenda card reports its read error. Keep the
                # independently stored local plan/reminders visible in Today.
                published = None
            agenda_pending = published is not None and bool(published.events)
            if agenda_pending:
                suffix = f"{len(published.events)} fecha{'s' if len(published.events) != 1 else ''} en Brightspace"
                if published.stale:
                    suffix += " · copia sin actualizar"
                linea = f"{linea} · {suffix}" if routine_pending or n else suffix
        etiqueta = self._provider_label().capitalize()
        # Coherencia: nunca «Todo en orden» mientras el proveedor no está
        # disponible.
        if self._availability in ("sin_conexion", "no_disponible"):
            estado = f"Sin conexión · {etiqueta}"
        else:
            estado = f"Todo en orden · {etiqueta}"
        return TodayDTO(
            saludo=self._greeting(),
            linea_contexto=linea,
            proximos=proximos,
            confirmacion=confirmacion,
            estado_linea=estado,
            vacio=(n == 0 and confirmacion is None and not routine_pending and not agenda_pending),
        )

    def _routine_service(self):
        from asuna.routine.models import RoutineError
        if self._routine is None or self._closing:
            raise RoutineError("El plan del día no está disponible en esta configuración.")
        return self._routine

    async def get_routine_day(self, day: date | None = None):
        service = self._routine_service()
        instant = self._clock() if day is None else datetime.combine(day, time(12), tzinfo=self._zone)
        reminders = await self._reminder.list_reminders_today(now=instant) if self._reminder is not None else None
        return await service.snapshot(now=instant, reminder_total=reminders.total if reminders else 0)

    async def create_routine(self, draft, request_id):
        return await self._routine_service().create(draft, request_id)

    async def update_routine(self, ref, draft):
        return await self._routine_service().update(ref, draft)

    async def finish_routine(self, ref, done=True):
        return await self._routine_service().finish(ref, done=done)

    async def remove_routine(self, ref):
        return await self._routine_service().remove(ref)

    async def save_routine_preferences(self, values, expected_version):
        return await self._routine_service().save_preferences(values, expected_version)

    def _notion_service(self):
        from asuna.notion.errors import NotionError
        if self._closing or self._notion is None:
            raise NotionError('Notion no está disponible en esta configuración.')
        return self._notion

    async def notion_connected(self):
        return await self._notion_service().connected()

    async def connect_notion(self, opener):
        return await self._notion_service().connect(opener)

    async def disconnect_notion(self):
        return await self._notion_service().disconnect()

    async def prepare_notion_note(self, request_id, **values):
        return await self._notion_service().prepare(request_id, **values)

    async def publish_notion_note(self, request_id, review_token):
        return await self._notion_service().publish(request_id, review_token)

    async def recover_notion_note(self, request_id, page):
        return await self._notion_service().recover(request_id, page)

    def _local_notes_service(self):
        from asuna.actions_local import ExportError
        if self._closing or self._local_notes is None:
            raise ExportError('La exportación local no está disponible en esta configuración.')
        return self._local_notes

    async def prepare_local_note(self, request_id, source, folder, filename):
        return await self._local_notes_service().prepare(request_id, source, folder, filename)

    async def execute_local_note(self, request_id, review_token, current_source):
        return await self._local_notes_service().execute(request_id, review_token, current_source)

    async def verify_local_note(self, request_id):
        return await self._local_notes_service().verify(request_id)

    async def review_note_copies(self, notes):
        from asuna.worker_vm import NotesJob, WorkerError
        if self._closing or self._notes_worker is None:
            raise WorkerError('unavailable', 'El entorno de revisión no está disponible.')
        return await self._notes_worker.run(NotesJob(tuple(notes)))

    def _agenda_service(self):
        from asuna.agenda.models import AgendaError
        if self._closing or self._agenda is None:
            raise AgendaError('disabled')
        return self._agenda

    async def get_agenda_day(self, day=None):
        return await self._agenda_service().snapshot(day=day)

    async def connect_agenda(self, url, expected_version):
        return await self._agenda_service().connect(url, expected_version)

    async def sync_agenda(self):
        return await self._agenda_service().sync()

    async def disconnect_agenda(self, expected_version):
        return await self._agenda_service().disconnect(expected_version)

    # ------------------------------------------------------------------
    # Commands
    # ------------------------------------------------------------------

    async def create_session(self) -> SessionListItemDTO:
        now = self._clock()
        session_id = f"desktop-{uuid.uuid4().hex[:12]}"
        await self._session.create_session(session_id, now)
        return SessionListItemDTO(
            session_id=session_id,
            titulo=self._base_title(now.astimezone(self._zone)),
            creada_iso=now.isoformat(),
            turnos=0,
            activa=True,
        )

    def get_presence(self) -> PresenceDTO:
        """Proyección visual del estado confirmado; sin I/O, commit ni texto.

        El consumidor puede refrescar el decaimiento, pero no generar impulsos.
        La disponibilidad del proveedor no altera este canal.
        """
        return dto_de_presencia(self._conversation.leer_presencia(self._clock()))

    def set_avatar_integrated(self, integrated: bool) -> None:
        self._conversation.set_avatar_integrated(integrated)

    def bind_avatar(self, port) -> None:
        self._conversation.bind_avatar(port)

    async def get_document(self, session_id: str) -> DocumentStatusDTO:
        available = self._documents is not None and self._provider_name in ("local", "fake")
        if self._documents is None or self._closing or session_id in self._deleted_sessions:
            return DocumentStatusDTO(available=available)
        document = await self._documents.get(session_id)
        space = await self._documents.get_space(session_id)
        inventory = await self._documents.list_documents(session_id) if space is not None else ()
        return DocumentStatusDTO(available=available,
            name=document.name if document else None, pages=len(document.pages) if document else 0,
            unreadable_pages=document.unreadable_pages if document else 0,
            space_name=space.name if space is not None else None,
            document_count=len(inventory) if space is not None else int(document is not None))

    def _study_service(self, session_id: str | None = None):
        if self._documents is None:
            raise PdfError("unavailable")
        if self._closing or (session_id is not None and session_id in self._deleted_sessions):
            raise PdfError("busy")
        return self._documents

    async def list_study_spaces(self) -> tuple[StudySpaceDTO, ...]:
        return tuple(space_dto(space) for space in await self._study_service().list_spaces())

    async def get_study_space(self, session_id: str) -> StudySpaceDTO | None:
        space = await self._study_service(session_id).get_space(session_id)
        return space_dto(space) if space is not None else None

    async def list_study_documents(self, session_id: str) -> tuple[StudyDocumentDTO, ...]:
        return tuple(document_dto(document) for document in
                     await self._study_service(session_id).list_documents(session_id))

    async def read_study_page(self, session_id: str, document_id: str, page: int) -> StudyPageDTO:
        return page_dto(await self._study_service(session_id).get_page(session_id, document_id, page))

    async def _study_change(self, session_id: str, operation):
        """Share the same exclusion boundary as chat and legacy attachments."""
        self._study_service(session_id)
        if self._provider_name not in ("local", "fake"):
            raise PdfError("local_only")
        if (session_id in self._uncertain_sessions or session_id in self._session_operations
                or self._session_sends.get(session_id, 0)):
            raise PdfError("busy")
        self._session_operations.add(session_id)
        try:
            if await self.get_pending_confirmation(session_id) is not None:
                raise PdfError("busy")
            if self._memory is not None and await self._memory.has_reserved_interaction(session_id):
                raise PdfError("busy")
            return await operation(self._documents)
        finally:
            self._session_operations.discard(session_id)

    async def create_study_space(self, session_id: str, name: str) -> StudySpaceDTO:
        async def create(service):
            space = await service.create_space(name)
            await service.bind_space(session_id, space.id)
            return space_dto(space)
        return await self._study_change(session_id, create)

    async def select_study_space(self, session_id: str, space_id: str | None) -> StudySpaceDTO | None:
        async def select(service):
            space = await service.bind_space(session_id, space_id)
            return space_dto(space) if space is not None else None
        return await self._study_change(session_id, select)

    async def add_study_document(self, session_id: str, path: str) -> StudyDocumentDTO:
        async def add(service):
            return document_dto(await service.add_document(session_id, path))
        return await self._study_change(session_id, add)

    async def remove_study_document(self, session_id: str, document_id: str) -> bool:
        async def remove(service):
            return await service.remove_document(session_id, document_id)
        return await self._study_change(session_id, remove)

    async def attach_document(self, session_id: str, path: str) -> DocumentStatusDTO:
        return await self._change_document(session_id, path)

    async def remove_document(self, session_id: str) -> DocumentStatusDTO:
        return await self._change_document(session_id, None)

    async def _change_document(self, session_id: str, path: str | None) -> DocumentStatusDTO:
        if self._documents is None:
            raise PdfError("unavailable")
        if path is not None and self._provider_name not in ("local", "fake"):
            raise PdfError("local_only")
        if (self._closing or session_id in self._deleted_sessions or session_id in self._uncertain_sessions
                or session_id in self._session_operations or self._session_sends.get(session_id, 0)):
            raise PdfError("busy")
        self._session_operations.add(session_id)
        try:
            if await self.get_pending_confirmation(session_id) is not None:
                raise PdfError("busy")
            if self._memory is not None and await self._memory.has_reserved_interaction(session_id):
                raise PdfError("busy")
            if path is None:
                await self._documents.remove(session_id)
            else:
                await self._documents.attach(session_id, path)
            return await self.get_document(session_id)
        finally:
            self._session_operations.discard(session_id)

    async def delete_session(self, session_id: str) -> CommandStatus:
        """Borra historial/resumen tras confirmación de la UI, no el Cuaderno.

        Exclusión con envíos de ESTA fachada; no cancela propuestas ni ejecuta
        su confirmación. Los ids retirados no se reutilizan en este runtime.
        """
        if (self._closing or session_id in self._session_operations
                or self._session_sends.get(session_id, 0)
                or session_id in self._uncertain_sessions):
            return CommandStatus.UNAVAILABLE
        if session_id in self._deleted_sessions:
            return CommandStatus.GONE
        self._session_operations.add(session_id)
        try:
            if (self._memory is not None
                    and await self._memory.has_reserved_interaction(session_id)):
                return CommandStatus.UNAVAILABLE
            # Conserva también la detección de recordatorios legacy sin reserva.
            if await self.get_pending_confirmation(session_id) is not None:
                return CommandStatus.UNAVAILABLE
            # Marcar ANTES del await: cancelación con commit durable no permite
            # que un envío tardío recree el historial en este runtime.
            self._deleted_sessions.add(session_id)
            try:
                deleted = await self._session.clear(session_id)
            except (Exception, asyncio.CancelledError):
                self._uncertain_sessions.add(session_id)
                raise
            return CommandStatus.OK if deleted else CommandStatus.GONE
        finally:
            self._session_operations.discard(session_id)

    async def send_message_stream(self, session_id: str, text: str, on_speech) -> ChatReplyDTO:
        return await self.send_message(session_id, text, on_speech=on_speech)

    async def send_message_observed(self, session_id: str, text: str, on_speech, on_progress) -> ChatReplyDTO:
        return await self.send_message(session_id, text, on_speech=on_speech, on_progress=on_progress)

    async def send_message(self, session_id: str, text: str, *, on_speech=None, on_progress=None,
                           study_selection: tuple[str, int] | None = None,
                           study_task: str | None = None) -> ChatReplyDTO:
        if session_id in self._deleted_sessions or session_id in self._session_operations:
            return ChatReplyDTO(texto="Esta conversación no está disponible; abre otra.",
                                provider="core", persistida=False)
        self._session_sends[session_id] = self._session_sends.get(session_id, 0) + 1
        try:
            return await self._send_message(session_id, text, on_speech=on_speech, on_progress=on_progress,
                                             study_selection=study_selection, study_task=study_task)
        finally:
            remaining = self._session_sends[session_id] - 1
            if remaining:
                self._session_sends[session_id] = remaining
            else:
                del self._session_sends[session_id]

    async def _send_message(self, session_id: str, text: str, *, on_speech=None, on_progress=None,
                            study_selection: tuple[str, int] | None = None,
                            study_task: str | None = None) -> ChatReplyDTO:
        if self._closing:
            return ChatReplyDTO(
                texto="El cierre ya comenzó; inténtalo al abrir de nuevo.",
                provider="core",
                persistida=False,
            )
        try:
            reply = await self._conversation.handle(
                session_id, text, now=self._clock(),
                **({"on_speech": on_speech} if on_speech is not None else {}),
                **({"on_progress": on_progress} if on_progress is not None else {}),
                **({"study_selection": study_selection} if study_selection is not None else {}),
                **({"study_task": study_task} if study_task is not None else {}),
            )
        except limit_notices.STOPPING_ERRORS as error:
            if isinstance(error, LLMSpendLimitError):
                self._set_availability("no_disponible")
            return ChatReplyDTO(
                texto=limit_notices.notice_for(error),
                provider="core",
                persistida=False,
            )
        except LLMAuthenticationError:
            self._set_availability("no_disponible")
            return ChatReplyDTO(
                texto="El proveedor rechazó la autenticación.",
                provider="core",
                persistida=False,
            )
        except LLMConnectionError:
            self._set_availability("sin_conexion")
            # La excepción acredita una conexión fallida, no su causa.
            texto = "No puedo conectar con el proveedor; ahora mismo no puedo conversar."
            return ChatReplyDTO(texto=texto, provider="core", persistida=False)
        except LLMInvalidResponseError as error:
            # Respuesta inválida que PUDO consumir tokens: el gateway ya
            # contabilizó `error.usage` antes de propagarla. Si existe uso
            # consumido, el presupuesto cambió: exactamente UNA señal, sin
            # payload. Sin usage no se emite nada. La respuesta segura y la
            # disponibilidad histórica se conservan.
            self._set_availability("no_disponible")
            if error.usage is not None:
                self._events.emit(EventKind.BUDGET_CHANGED)
            return ChatReplyDTO(
                texto="No pude completar el intercambio; inténtalo de nuevo.",
                provider="core",
                persistida=False,
            )
        except (LLMTimeoutError, LLMRateLimitError, LLMProviderError) as error:
            self._set_availability("no_disponible")
            if isinstance(error, LLMTimeoutError):
                # Se apuntó con una cuenta prudente (ver gateway): cambió el gasto.
                self._events.emit(EventKind.BUDGET_CHANGED)
            return ChatReplyDTO(
                texto="No pude completar el intercambio; inténtalo de nuevo.",
                provider="core",
                persistida=False,
            )
        self._set_availability("disponible")
        if reply.llm_called:
            # El intercambio tocó el presupuesto (nube contabilizada, local a
            # costo cero, respuesta incompleta contabilizada o registro en
            # fail-closed): exactamente UNA señal, sin payload privado. Las
            # intercepciones del núcleo (llm_called=False) y las peticiones
            # bloqueadas ANTES del proveedor no emiten.
            self._events.emit(EventKind.BUDGET_CHANGED)
        hay_conf = await self.get_pending_confirmation(session_id) is not None
        if hay_conf:
            self._events.emit(EventKind.PROPOSAL_PENDING_CHANGED, session_id)
        # `persistida` es la VERDAD del núcleo: una respuesta incompleta o un
        # fallo de persistencia se muestran, pero el intercambio no se guardó.
        return ChatReplyDTO(
            texto=reply.text,
            provider=reply.provider,
            completa=reply.complete,
            rechazada=reply.scope_category in _REFUSED,
            hay_confirmacion=hay_conf,
            persistida=reply.persisted,
            avatar_gesture=reply.avatar_gesture,
            tarea_manos=getattr(reply, "hands_task_id", None),
            aviso=self._heads_up(),
        )

    def _heads_up(self) -> str | None:
        if self._budget is not None and self._budget.take_warning():
            return limit_notices.INTERFACE_ALMOST
        return None

    async def charge_voice(self, cost_mxn: Decimal, provider: str, model: str) -> None:
        """Apunta lo que va a costar una frase hablada, antes de mandarla."""
        await self._budget.charge(cost_mxn, provider, model)
        self._events.emit(EventKind.BUDGET_CHANGED)

    # --- Manos -----------------------------------------------------------------
    @property
    def hands_available(self) -> bool:
        return self._hands is not None and bool(self._hands.available_routes())

    @property
    def observation_state(self):
        from asuna.hands.live_observation import ObservationState
        return self._hands.observation.state if self._hands else ObservationState()

    def observe_subscribe(self, callback):
        return self._hands.observation.subscribe(callback) if self._hands else lambda: None

    async def observe_windows(self):
        return await self._hands.observation.choices() if self._hands and not self._closing else ()

    @property
    def remote_observation_available(self):
        return self._hands is not None and self._hands.ports.describe_remote_vision is not None

    def observe_start(self, session_id, window, *, allow_remote_images=False):
        if self._hands is not None and not self._closing:
            self._hands.observation.start(session_id, window, allow_remote_images=allow_remote_images)

    def observe_stop(self):
        if self._hands is not None:
            self._hands.observation.stop()

    async def hands_ready_for_update(self) -> bool:
        if self._hands is None:
            return True
        return await self._hands.ready_for_update()

    async def hands_browser_status(self) -> str:
        if self._hands is None:
            return "unavailable"
        return await self._hands.browser_connection_status()

    async def hands_popup_connection(self, *, browser: str | None = None, save: bool = False):
        if self._hands is None:
            return {"state": "unavailable", "browser": "opera_gx"}
        return self._hands.configure_popup_connection(browser) if save else self._hands.popup_connection_info()

    async def hands_task(self, task_id: str | None = None,
                         session_id: str | None = None):
        """Tarea activa, la indicada o la última de la sesión (DTO sin contenido en repr)."""
        if self._hands is None:
            return None
        from asuna.interfaces.presentation.hands_dtos import dto_from_snapshot

        if task_id is not None:
            snap = await self._hands.snapshot(task_id)
        else:
            snap = self._hands.active_snapshot() or await self._hands.latest(session_id)
        return dto_from_snapshot(snap) if snap is not None else None

    async def hands_command(self, command: str, task_id: str | None = None,
                            escalation_id: str | None = None, response_text: str | None = None) -> CommandStatus:
        """accept / reject / stop / pause / resume / allow / deny /
        stop_services. `allow`/`deny` llevan la pregunta que el usuario vio
        (`escalation_id`): si ya es otra, no se decide nada. Devuelve OK solo
        si algo ocurrió de verdad."""
        if self._hands is None:
            return CommandStatus.UNAVAILABLE
        if self._closing and command != "stop":
            return CommandStatus.UNAVAILABLE
        from asuna.hands.models import HandsError
        from asuna.hands.service import TaskBusy

        done: object = True
        try:
            if command == "accept" and task_id:
                await self._hands.accept(task_id)
            elif command == "reject" and task_id:
                await self._hands.reject(task_id)
            elif command == "stop":
                done = await self._hands.stop(task_id) is not None
            elif command == "pause":
                done = await self._hands.pause(task_id)
            elif command == "resume":
                done = await self._hands.resume(task_id)
            elif command in ("allow", "deny") and task_id:
                done = await self._hands.decide(task_id, command == "allow", escalation_id, response_text)
            elif command == "stop_services" and task_id:
                done = await self._hands.stop_services(task_id) > 0
            else:
                return CommandStatus.UNAVAILABLE
        except (HandsError, TaskBusy):
            return CommandStatus.UNAVAILABLE
        return CommandStatus.OK if done else CommandStatus.UNAVAILABLE

    async def hands_history(self, limit: int = 30):
        """Tareas recientes del propietario; consultar no ejecuta ni autoriza acciones."""
        if self._hands is None or self._closing:
            return ()
        from asuna.interfaces.presentation.hands_dtos import dto_from_snapshot

        return tuple(dto_from_snapshot(s) for s in await self._hands.history(limit))

    def hands_emergency_stop(self) -> None:
        if self._hands is not None:
            self._hands.emergency_stop()

    def hands_protect(self, provider) -> None:  # noqa: ANN001
        """PIDs propios de Shoko (p. ej. el Player del avatar) que Manos nunca toca."""
        if self._hands is not None:
            self._hands.protected_pids_provider = provider

    def hands_hotkey_active(self) -> bool:
        return self._hands is not None and self._hands.hotkey_active()

    def hands_ui_hotkey(self, active: bool) -> None:
        """La interfaz registró (o soltó) el atajo global de parada: el
        anfitrión de escritorio no intenta registrar el mismo acorde."""
        if self._hands is not None:
            self._hands.ui_hotkey_active = bool(active)

    async def confirm_pending_action(
        self, ref: PendingActionRef
    ) -> PendingActionResult:
        if self._closing:
            return PendingActionResult(status=CommandStatus.UNAVAILABLE)
        if ref.capability_kind == "memory":
            if self._memory is None:
                return PendingActionResult(status=CommandStatus.UNAVAILABLE)
            result = await self._memory.confirm_ref(
                ref.session_id, ref.action_id, ref.row_version
            )
            if result.kind == "stale":
                return PendingActionResult(status=CommandStatus.STALE)
            consumed = _CONSUMED_WITHOUT_CHANGE.get(result.kind)
            if consumed is not None:
                # Nada guardado ni corregido (sin MEMORY_CHANGED), pero la
                # propuesta de la sesión desapareció.
                self._events.emit(
                    EventKind.PROPOSAL_PENDING_CHANGED, ref.session_id
                )
                return PendingActionResult(status=consumed)
            if result.kind == "reinforced_needed":
                card = await self.get_pending_confirmation(ref.session_id)
                return PendingActionResult(
                    status=CommandStatus.REINFORCE_NEEDED, tarjeta=card
                )
            self._events.emit(EventKind.MEMORY_CHANGED)
            self._events.emit(EventKind.PROPOSAL_PENDING_CHANGED, ref.session_id)
            return PendingActionResult(status=CommandStatus.OK)
        if self._reminder is None:
            return PendingActionResult(status=CommandStatus.UNAVAILABLE)
        rr = await self._reminder.confirm_ref(
            ref.session_id, ref.action_id, ref.row_version
        )
        if rr.status == "stale":
            return PendingActionResult(status=CommandStatus.STALE)
        if rr.status == "incomplete":
            return PendingActionResult(status=CommandStatus.INCOMPLETE)
        self._events.emit(EventKind.REMINDERS_CHANGED)
        self._events.emit(EventKind.PROPOSAL_PENDING_CHANGED, ref.session_id)
        return PendingActionResult(status=CommandStatus.OK)

    async def reject_pending_action(
        self, ref: PendingActionRef
    ) -> PendingActionResult:
        if self._closing:
            return PendingActionResult(status=CommandStatus.UNAVAILABLE)
        if ref.capability_kind == "memory":
            if self._memory is None:
                return PendingActionResult(status=CommandStatus.UNAVAILABLE)
            status = await self._memory.reject_ref(
                ref.session_id, ref.action_id, ref.row_version
            )
        else:
            if self._reminder is None:
                return PendingActionResult(status=CommandStatus.UNAVAILABLE)
            status = await self._reminder.reject_ref(
                ref.session_id, ref.action_id, ref.row_version
            )
        if status != "ok":
            return PendingActionResult(status=CommandStatus.STALE)
        self._events.emit(EventKind.PROPOSAL_PENDING_CHANGED, ref.session_id)
        return PendingActionResult(status=CommandStatus.OK)

    async def reveal_memory(
        self, ref: CandidateRef, reinforced_ok: bool = False
    ) -> RevealResult:
        if self._closing or self._memory is None:
            return RevealResult(status=CommandStatus.UNAVAILABLE)
        view = await self._memory.view_if_version(ref.memory_id, ref.row_version)
        if view is None:
            # Cambió o desapareció: jamás se revela la versión nueva.
            return RevealResult(status=CommandStatus.STALE)
        if (
            view.sensitivity is Sensitivity.HIGHLY_SENSITIVE
            and not reinforced_ok
        ):
            # Segundo paso reforzado con la MISMA versión esperada.
            return RevealResult(status=CommandStatus.REINFORCE_NEEDED)
        return RevealResult(
            status=CommandStatus.OK,
            detalle=MemoryDetailDTO(
                memory_id=view.id,
                contenido=view.content,
                sensibilidad=view.sensitivity.value,
                categoria=view.category_general.value,
                fecha_iso=view.date,
                # Línea humana REAL (misma que el inventario); Qt no ve ISO.
                revision_line=self._revision_line(view.review_due),
            ),
        )

    async def forget_memory(self, ref: CandidateRef) -> CommandStatus:
        if self._closing or self._memory is None:
            return CommandStatus.UNAVAILABLE
        released: list[str] = []
        try:
            await self._memory.forget(
                ref.memory_id, ref.row_version, released_sessions=released
            )
        except MemoryNotFoundError:
            return CommandStatus.GONE
        except MemoryConflictError:
            return CommandStatus.STALE
        except MemoryError:
            return CommandStatus.STALE
        self._events.emit(EventKind.MEMORY_CHANGED)
        # Las propuestas de corrección que apuntaban al recuerdo cayeron con
        # él: se avisa SOLO a esas sesiones para que retiren su tarjeta.
        for session_id in dict.fromkeys(released):
            self._events.emit(EventKind.PROPOSAL_PENDING_CHANGED, session_id)
        return CommandStatus.OK

    async def complete_reminder(self, ref: ReminderRef) -> CommandStatus:
        return await self._reminder_ref_op(
            ref, lambda: self._reminder.complete_ref(
                ref.reminder_id, ref.row_version
            )
        )

    async def cancel_reminder(self, ref: ReminderRef) -> CommandStatus:
        return await self._reminder_ref_op(
            ref, lambda: self._reminder.cancel_ref(
                ref.reminder_id, ref.row_version
            )
        )

    async def snooze_reminder(
        self, ref: ReminderRef, minutes: int
    ) -> CommandStatus:
        # Posponer solo aplica a recordatorios ENTREGADOS (el núcleo lo exige).
        return await self._reminder_ref_op(
            ref, lambda: self._reminder.snooze_ref(
                ref.reminder_id, minutes, ref.row_version
            )
        )

    async def propose_reminder(
        self, session_id: str, draft: StructuredReminderDraft
    ) -> ConfirmCardDTO | ReminderQuestionDTO | None:
        """Propuesta de creación desde el formulario ESTRUCTURADO. Devuelve una
        `ConfirmCardDTO` (confirmable), una `ReminderQuestionDTO` (aún no
        confirmable: pasado/DST) o None si la operación no está disponible
        (cierre en curso o capacidad deshabilitada). Solo una propuesta
        confirmable persiste (cifrada)."""
        if self._closing or self._reminder is None:
            return None
        try:
            outcome = await self._reminder.propose_structured(
                session_id, _draft_to_input(draft)
            )
        except PendingProposalExistsError:
            # Ya hay una propuesta viva en esta sesión: devuelve su tarjeta.
            return await self.get_pending_confirmation(session_id)
        if outcome.stage == "question":
            assert outcome.question is not None
            return _question_dto(outcome.question)
        card = await self.get_pending_confirmation(session_id)
        self._events.emit(EventKind.PROPOSAL_PENDING_CHANGED, session_id)
        return card

    def get_reminder_editor_context(self) -> ReminderEditorContextDTO:
        """Contexto TEMPORAL para el editor, desde la MISMA fuente de reloj y
        zona horaria que usa el resto de la fachada (`self._clock`/`self._zone`,
        derivados de `settings.timezone`). La vista jamás consulta el reloj del
        sistema ni la configuración por su cuenta.

        Es SÍNCRONO y no toca almacenamiento: solo lee el reloj inyectado.
        `vigente_hasta` fija el contrato operativo de vigencia; pasada esa
        frontera, las ayudas temporales degradan a neutras hasta que llegue un
        contexto nuevo."""
        ahora = self._clock()
        local = ahora.astimezone(self._zone)
        return ReminderEditorContextDTO(
            zona_horaria=str(self._zone),
            ahora_local=local,
            generado_en=local,
            vigente_hasta=local + VIGENCIA_CONTEXTO_EDITOR,
        )

    async def get_reminder_draft(
        self, ref: ReminderRef
    ) -> StructuredReminderDraft | None:
        """Borrador ESTRUCTURADO para precargar el editor de edición (contenido +
        recurrencia + horario). None si no está disponible o el recordatorio ya
        no existe."""
        if self._closing or self._reminder is None:
            return None
        editable = await self._reminder.get_editable(ref.reminder_id)
        if editable is None:
            return None
        return StructuredReminderDraft(
            contenido=editable.content,
            recurrencia=ReminderRecurrenceKind(editable.kind.value),
            fecha=editable.date_local,
            hora=editable.time_local,
            dias_semana=editable.days_of_week,
            dia_mes=editable.day_of_month,
            intervalo_min=(
                editable.interval_seconds // 60
                if editable.interval_seconds is not None
                else None
            ),
        )

    async def preview_edit(
        self, ref: ReminderRef, draft: StructuredReminderDraft
    ) -> ReminderPreviewDTO | ReminderQuestionDTO | None:
        """Vista previa EFÍMERA de una edición (no muta, no persiste). None si no
        está disponible o el recordatorio ya no existe."""
        if self._closing or self._reminder is None:
            return None
        try:
            lines = await self._reminder.edit_preview_structured(
                ref.reminder_id, _draft_to_input(draft)
            )
        except ProposalIncompleteError as error:
            return _question_dto(error.question)
        except ReminderNotFoundError:
            return None
        return ReminderPreviewDTO(
            operacion="editar",
            lineas=tuple(lines),
            reminder_id=ref.reminder_id,
            expected_version=ref.row_version,
        )

    async def apply_edit(
        self, ref: ReminderRef, draft: StructuredReminderDraft
    ) -> CommandStatus:
        """Aplica una edición por referencia versionada (efímera: sin
        PendingAction). El núcleo valida id + row_version atómicamente."""
        if self._closing or self._reminder is None:
            return CommandStatus.UNAVAILABLE
        try:
            result = await self._reminder.edit_apply_ref(
                ref.reminder_id, ref.row_version, _draft_to_input(draft)
            )
        except ProposalIncompleteError:
            return CommandStatus.INCOMPLETE
        except ReminderNotFoundError:
            return CommandStatus.GONE
        mapping = {
            "ok": CommandStatus.OK,
            "incomplete": CommandStatus.INCOMPLETE,
            "stale": CommandStatus.STALE,
            "obsolete": CommandStatus.OBSOLETE,
            "gone": CommandStatus.GONE,
        }
        status = mapping.get(result, CommandStatus.OBSOLETE)
        if status is CommandStatus.OK:
            self._events.emit(EventKind.REMINDERS_CHANGED)
        return status

    # ------------------------------------------------------------------
    # Internos
    # ------------------------------------------------------------------

    async def _reminder_ref_op(self, ref: ReminderRef, op) -> CommandStatus:
        """Ejecuta una operación por referencia versionada. El núcleo valida
        id + row_version atómicamente; una referencia obsoleta no muta nada."""
        if self._closing or self._reminder is None:
            return CommandStatus.UNAVAILABLE
        try:
            result = await op()
        except ReminderNotFoundError:
            return CommandStatus.GONE
        except ReminderError:
            return CommandStatus.OBSOLETE
        mapping = {
            "ok": CommandStatus.OK,
            "stale": CommandStatus.STALE,
            "obsolete": CommandStatus.OBSOLETE,
            "gone": CommandStatus.GONE,
        }
        status = mapping.get(result, CommandStatus.OBSOLETE)
        if status is CommandStatus.OK:
            self._events.emit(EventKind.REMINDERS_CHANGED)
        return status

    def _reminder_card(self, v, now: datetime | None = None) -> ReminderCardDTO:
        if now is None:
            now = self._clock()
        entregado = v.status == "delivered"
        claimed = v.status == "claimed"
        actionable = v.status in _ACTIONABLE_STATES
        nf = v.next_fire_utc
        atrasado = entregado or (nf is not None and nf <= now)
        return ReminderCardDTO(
            reminder_id=v.id,
            row_version=v.row_version,
            contenido=v.content,
            estado=v.status,
            cuando=v.local_line,
            recurrencia=v.recurrence_line,
            actualizado=getattr(v, "updated_line", ""),
            next_fire_iso=(nf.isoformat() if nf else None),
            puede_completar=actionable,
            puede_posponer=entregado,  # solo entregados (núcleo)
            puede_cancelar=actionable,
            puede_editar=actionable,
            atrasado=atrasado,
            procesando=claimed,  # notificación en curso: sin acciones
        )

    def _provider_label(self) -> str:
        return {"local": "local"}.get(self._provider_name, "nube")

    def _set_availability(self, value: str) -> None:
        if value != self._availability:
            self._availability = value
            self._events.emit(
                EventKind.PROVIDER_AVAILABILITY_CHANGED, value
            )

    def _franja(self) -> str:
        hour = self._clock().astimezone(self._zone).hour
        if hour < 12:
            return "mañana"
        if hour < 19:
            return "tarde"
        return "noche"

    def _greeting(self) -> str:
        saludo = {
            "mañana": "Buenos días",
            "tarde": "Buenas tardes",
            "noche": "Buenas noches",
        }[self._franja()]
        return f"{saludo}, {self._owner_display}."

    def _base_title(self, local: datetime) -> str:
        return (
            f"Conversación del {local.day} de {_MESES[local.month - 1]}, "
            f"{local:%H:%M}"
        )
