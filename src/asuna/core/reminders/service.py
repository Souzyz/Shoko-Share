"""ReminderService: operaciones deterministas de recordatorios (3B).

Reglas:
- El LLM no participa: parsing, fechas, estados y ejecución son del núcleo.
- Cifrado obligatorio (decisión 1): el contenido se cifra con FieldCrypto
  antes de tocar SQLite; el payload de una propuesta pendiente viaja como
  token Fernet en `pending_actions.params` y el `preview` persistido es
  genérico. La vista real de confirmación se reconstruye en memoria.
- Confirmación explícita (decisión 2): crear, editar y cancelar pasan por
  una propuesta con vista previa; nada se ejecuta sin el sí del usuario.
- Una sola propuesta activa por sesión (decisión 6); expirada jamás
  revive; la idempotency_key identifica la OPERACIÓN, no el contenido.
- Evidencia estructurada (decisión 3): cada operación real devuelve
  `ToolEvidence`; `status="ok"` autoriza afirmar solo esa operación.
- Nada se adivina (decisión 10): issues del parser, fechas pasadas y horas
  DST inexistentes/ambiguas producen preguntas tipadas.
- Privacidad: errores, eventos y logs sin contenido; los objetos con
  contenido (vistas en memoria) ocultan el contenido en su repr.
"""

from __future__ import annotations

import enum
import json
import uuid
from datetime import date, datetime, time, timedelta, timezone
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field

from asuna.core.reminders.models import (
    DeliveryOutcome,
    MonthlyPolicy,
    Recurrence,
    RecurrenceKind,
    ReminderActionKind,
    ReminderError,
    ReminderEventKind,
    ReminderNotFoundError,
    InvalidTransitionError,
    StructuredReminderInput,
    ToolEvidence,
)
from asuna.core.reminders.parser_es import (
    ParsedReminder,
    ParseIssue,
    merge,
    parse,
)
from asuna.core.reminders.recurrence import (
    WallClockIssue,
    next_occurrence,
    wall_to_utc_strict,
)
from asuna.security.crypto import FieldCrypto
from asuna.storage.repos.pending_actions import (
    PendingActionRow,
    PendingActionsRepo,
)
from asuna.storage.repos.reminders import (
    RecordatorioKeyset,
    ReminderEventRow,
    ReminderRow,
    RemindersRepo,
)
from asuna.storage.timefmt import to_utc_iso, utc_now

_WEEKDAY_ES = (
    "lunes",
    "martes",
    "miércoles",
    "jueves",
    "viernes",
    "sábado",
    "domingo",
)
_MONTH_ES = (
    "enero",
    "febrero",
    "marzo",
    "abril",
    "mayo",
    "junio",
    "julio",
    "agosto",
    "septiembre",
    "octubre",
    "noviembre",
    "diciembre",
)
_MONTH_ABBR_ES = (
    "ene", "feb", "mar", "abr", "may", "jun",
    "jul", "ago", "sep", "oct", "nov", "dic",
)

GENERIC_PREVIEW = "Propuesta de recordatorio pendiente de confirmación."


class PendingProposalExistsError(ReminderError):
    """Ya existe una propuesta activa en esta sesión (decisión 6)."""


class NoPendingProposalError(ReminderError):
    """No hay una propuesta pendiente válida y vigente en esta sesión."""


class ProposalNotConfirmableError(ReminderError):
    """La propuesta aún espera datos: no puede confirmarse todavía."""


class ProposalIncompleteError(ReminderError):
    """La operación exige un horario completo. Transporta la pregunta
    tipada, jamás el contenido."""

    def __init__(self, question: "ProposalQuestion") -> None:
        super().__init__(f"Falta información del horario: {question.value}.")
        self.question = question


class ProposalQuestion(str, enum.Enum):
    NEEDS_CONTENT = "needs_content"
    NEEDS_DATE = "needs_date"
    NEEDS_TIME = "needs_time"
    NEEDS_MERIDIEM = "needs_meridiem"
    PAST_DATETIME = "past_datetime"
    DST_NONEXISTENT = "dst_nonexistent"
    DST_AMBIGUOUS = "dst_ambiguous"


_ISSUE_TO_QUESTION = {
    ParseIssue.NEEDS_CONTENT: ProposalQuestion.NEEDS_CONTENT,
    ParseIssue.NEEDS_DATE: ProposalQuestion.NEEDS_DATE,
    ParseIssue.NEEDS_TIME: ProposalQuestion.NEEDS_TIME,
    ParseIssue.NEEDS_MERIDIEM: ProposalQuestion.NEEDS_MERIDIEM,
}


class ProposalOutcome(BaseModel):
    """Resultado de proponer/responder. El repr oculta la vista previa
    (contiene contenido)."""

    model_config = ConfigDict(frozen=True)

    stage: Literal["question", "preview"]
    question: ProposalQuestion | None = None
    preview_lines: tuple[str, ...] = ()
    action_id: str

    def __repr__(self) -> str:
        return (
            f"ProposalOutcome(stage={self.stage!r}, "
            f"question={self.question}, action_id={self.action_id!r})"
        )

    def __str__(self) -> str:
        return self.__repr__()


class ReminderView(BaseModel):
    """Vista en memoria con contenido descifrado. Repr sin contenido."""

    model_config = ConfigDict(frozen=True)

    id: str
    content: str
    status: str
    local_line: str
    recurrence_line: str
    # Fecha CORTA local de la última actualización (para el historial: cuándo se
    # completó/canceló/falló; jamás la fecha originalmente programada).
    updated_line: str = ""
    next_fire_utc: datetime | None = None
    attempt_count: int = 0
    row_version: int = 0

    def __repr__(self) -> str:
        return f"ReminderView(id={self.id!r}, status={self.status!r})"

    def __str__(self) -> str:
        return self.__repr__()


# Tope de la superficie Hoy (consolidación pre-voz): más que suficiente para
# un día real; el conteo real viaja aparte para que la línea sea honesta.
LIMITE_HOY = 200


class ReminderTodayList(BaseModel):
    """Los recordatorios de HOY (consolidación pre-voz): vistas ACOTADAS en el
    orden del día y el conteo real del día (SQL, sin descifrar). Repr sin
    contenido."""

    model_config = ConfigDict(frozen=True)

    items: tuple[ReminderView, ...] = ()
    total: int = 0

    def __repr__(self) -> str:
        return f"ReminderTodayList(items={len(self.items)}, total={self.total})"

    def __str__(self) -> str:
        return self.__repr__()


class ReminderActivePage(BaseModel):
    """Una página del tablero ACTIVO (consolidación pre-voz): vistas con su
    sección (0 pendientes, 1 hoy, 2 próximos) en el orden total del tablero,
    cursor de la siguiente página (None al final), total activo (SQL, sin
    descifrar) y el instante de referencia FIJADO para toda la secuencia de
    páginas. Repr sin contenido."""

    model_config = ConfigDict(frozen=True)

    items: tuple[tuple[ReminderView, int], ...] = ()
    siguiente: RecordatorioKeyset | None = None
    total: int = 0
    # Conteos REALES por sección (pendientes, hoy, próximos) con la misma
    # referencia; `total` es su suma.
    conteos: tuple[int, int, int] = (0, 0, 0)
    referencia: datetime

    def __repr__(self) -> str:
        return (
            f"ReminderActivePage(items={len(self.items)}, total={self.total}, "
            f"siguiente={self.siguiente is not None})"
        )

    def __str__(self) -> str:
        return self.__repr__()


class RefConfirmResult(BaseModel):
    """Resultado de confirmar una propuesta por referencia versionada. Repr sin
    contenido (la vista lo oculta por su cuenta)."""

    model_config = ConfigDict(frozen=True)

    status: Literal["ok", "stale", "incomplete"]
    view: ReminderView | None = None
    evidence: ToolEvidence | None = None

    def __repr__(self) -> str:
        return f"RefConfirmResult(status={self.status!r})"

    def __str__(self) -> str:
        return self.__repr__()


class ReminderEditableView(BaseModel):
    """Campos ESTRUCTURADOS de un recordatorio, para precargar el editor Desktop.
    Contenido descifrado en memoria; repr redactado. La fecha/hora son de pared
    local; en un one-shot ya disparado (sin next_fire) van en None."""

    model_config = ConfigDict(frozen=True)

    content: str
    kind: RecurrenceKind
    date_local: date | None = None
    time_local: time | None = None
    days_of_week: tuple[int, ...] = ()
    day_of_month: int | None = None
    interval_seconds: int | None = None

    def __repr__(self) -> str:  # sin contenido
        return f"ReminderEditableView(kind={self.kind.value!r})"

    def __str__(self) -> str:
        return self.__repr__()


class _Schedule(BaseModel):
    model_config = ConfigDict(frozen=True)

    recurrence: Recurrence
    first_fire_utc: datetime
    local_time: str  # representación de pared local relevante


class ReminderService:
    def __init__(
        self,
        reminders: RemindersRepo,
        pending: PendingActionsRepo,
        crypto: FieldCrypto,
        *,
        timezone_name: str,
        ttl_minutes: int = 10,
        show_toast_content: bool = False,
        owner_id: str = "max",
        reservations=None,
        clock=None,
    ) -> None:
        self._reminders = reminders
        self._pending = pending
        self._crypto = crypto
        self._timezone_name = timezone_name
        self._zone = ZoneInfo(timezone_name)
        self._ttl = timedelta(minutes=ttl_minutes)
        self._show_toast_content = show_toast_content
        self._owner_id = owner_id
        # Coordinación global de propuestas (memoria + recordatorios). None =
        # comportamiento del Bloque 3B (solo candado por sesión de reminders);
        # inyectada = candado global entre dominios.
        self._reservations = reservations
        self._clock = clock if clock is not None else utc_now

    # ------------------------------------------------------------------
    # Propuesta y confirmación (chat y CLI comparten este flujo).
    # ------------------------------------------------------------------

    def _key_prefix(self, session_id: str) -> str:
        return f"reminder:{session_id}:"

    def _encrypt_payload(self, payload: dict) -> str:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        return self._crypto.encrypt(raw).decode("ascii")

    def _decrypt_payload(self, params: str) -> dict:
        return json.loads(self._crypto.decrypt(params.encode("ascii")))

    async def _persist_pending(
        self,
        session_id: str,
        parsed: ParsedReminder,
        action_id: str,
        now: datetime,
    ) -> bool:
        """Persiste el `ParsedReminder` como propuesta pendiente CIFRADA, con
        garantía atómica de una sola propuesta activa por sesión. Ruta ÚNICA de
        cifrado + reserva para el flujo textual y el estructurado (sin
        duplicación). Devuelve True si insertó, False si ya había una activa."""
        payload = {"kind": "create", "parsed": parsed.model_dump(mode="json")}
        prefix = self._key_prefix(session_id)
        action = PendingActionRow(
            id=action_id,
            tool_name="reminder.create",
            params=self._encrypt_payload(payload),
            preview=GENERIC_PREVIEW,  # persistido: genérico, no sensible
            idempotency_key=f"{prefix}{action_id}",
            created_at=now,
            expires_at=now + self._ttl,
        )
        # Con coordinación global inyectada, la reserva (BEGIN IMMEDIATE) excluye
        # también las propuestas de memoria; sin ella, el candado por sesión de
        # reminders del Bloque 3B.
        if self._reservations is not None:
            from asuna.storage.repos.pending_actions import (
                insert_pending_on_conn,
            )

            return await self._reservations.reserve(
                self._owner_id,
                session_id,
                "reminder",
                action_id,
                now,
                action.expires_at,
                insert_fn=lambda conn: insert_pending_on_conn(conn, action),
            )
        return await self._pending.insert_if_no_active(action, prefix, now)

    async def propose(self, session_id: str, text: str) -> ProposalOutcome:
        now = self._clock()
        parsed = parse(text, today=now.astimezone(self._zone).date())
        action_id = uuid.uuid4().hex
        # Ruta textual: persiste primero (iterativa: se responde/fusiona luego),
        # después evalúa.
        if not await self._persist_pending(session_id, parsed, action_id, now):
            raise PendingProposalExistsError(
                "Ya hay una propuesta pendiente en esta sesión; confírmala, "
                "recházala o pide cancelarla antes de proponer otra."
            )
        return self._outcome_for(parsed, action_id, now)

    async def propose_structured(
        self, session_id: str, structured: StructuredReminderInput
    ) -> ProposalOutcome:
        """Propuesta desde el formulario ESTRUCTURADO (Desktop). Converge con la
        ruta textual en `ParsedReminder` → `_evaluate`/`_preview_lines` (jamás se
        fabrica una frase para el parser). Evalúa PRIMERO: si aún no es
        confirmable (fecha pasada, hora DST inexistente/ambigua) devuelve una
        pregunta tipada SIN persistir ninguna PendingAction; solo una propuesta
        confirmable se persiste cifrada."""
        now = self._clock()
        parsed = self._parsed_from_structured(structured)
        question, schedule = self._evaluate(parsed, now)
        if question is not None or schedule is None:
            return ProposalOutcome(
                stage="question",
                question=question or ProposalQuestion.NEEDS_TIME,
                action_id="",  # no se persistió: no hay acción
            )
        action_id = uuid.uuid4().hex
        if not await self._persist_pending(session_id, parsed, action_id, now):
            raise PendingProposalExistsError(
                "Ya hay una propuesta pendiente en esta sesión; confírmala, "
                "recházala o pide cancelarla antes de proponer otra."
            )
        return self._outcome_for(parsed, action_id, now)

    @staticmethod
    def _parsed_from_structured(
        structured: StructuredReminderInput,
    ) -> ParsedReminder:
        """Normaliza el input estructurado a un `ParsedReminder` de forma
        determinista (sin parser, sin texto). El punto de convergencia con la
        ruta textual: ambos alimentan `_evaluate`."""
        kind = structured.kind
        if kind is RecurrenceKind.ONCE:
            return ParsedReminder(
                content=structured.content,
                date_local=structured.date_local,
                date_explicit=True,
                time_local=structured.time_local,
                recurrence_kind=None,  # one-shot absoluto
            )
        if kind is RecurrenceKind.DAILY:
            return ParsedReminder(
                content=structured.content,
                time_local=structured.time_local,
                recurrence_kind=RecurrenceKind.DAILY,
            )
        if kind is RecurrenceKind.WEEKLY:
            return ParsedReminder(
                content=structured.content,
                time_local=structured.time_local,
                recurrence_kind=RecurrenceKind.WEEKLY,
                days_of_week=structured.days_of_week,
            )
        if kind is RecurrenceKind.MONTHLY:
            return ParsedReminder(
                content=structured.content,
                time_local=structured.time_local,
                recurrence_kind=RecurrenceKind.MONTHLY,
                day_of_month=structured.day_of_month,
            )
        return ParsedReminder(
            content=structured.content,
            recurrence_kind=RecurrenceKind.INTERVAL,
            interval_seconds=structured.interval_seconds,
        )

    async def _release_reservation(
        self, session_id: str, proposal_ref: str
    ) -> None:
        # Liberación por token (proposal_ref = action_id de la propuesta): una
        # liberación tardía de una reserva vieja no puede borrar otra nueva de
        # la misma sesión (carrera ABA entre reminder y memoria).
        if self._reservations is not None:
            await self._reservations.release(
                self._owner_id, session_id, proposal_ref
            )

    async def pending_outcome(
        self, session_id: str
    ) -> ProposalOutcome | None:
        """Estado actual de la propuesta activa (None si no hay)."""
        now = self._clock()
        actions = await self._pending.find_pending(
            self._key_prefix(session_id), now
        )
        if not actions:
            return None
        action = actions[0]
        parsed = ParsedReminder.model_validate(
            self._decrypt_payload(action.params)["parsed"]
        )
        return self._outcome_for(parsed, action.id, now)

    async def pending_ref(
        self, session_id: str
    ) -> tuple[str, int, tuple[str, ...]] | None:
        """Referencia versionada de la propuesta viva y CONFIRMABLE de la
        sesión, para la tarjeta de confirmación: (action_id, row_version,
        líneas de vista previa). None si no hay o aún faltan datos (etapa de
        pregunta): eso se resuelve en el chat, no como tarjeta."""
        now = self._clock()
        actions = await self._pending.find_pending(
            self._key_prefix(session_id), now
        )
        if not actions:
            return None
        action = actions[0]
        parsed = ParsedReminder.model_validate(
            self._decrypt_payload(action.params)["parsed"]
        )
        outcome = self._outcome_for(parsed, action.id, now)
        if outcome.stage != "preview":
            return None
        return (action.id, action.row_version, outcome.preview_lines)

    async def answer(self, session_id: str, text: str) -> ProposalOutcome:
        """Fusiona una respuesta del usuario con la propuesta activa."""
        now = self._clock()
        actions = await self._pending.find_pending(
            self._key_prefix(session_id), now
        )
        if not actions:
            raise NoPendingProposalError(
                "No hay una propuesta de recordatorio vigente en esta sesión."
            )
        action = actions[0]
        payload = self._decrypt_payload(action.params)
        parsed = ParsedReminder.model_validate(payload["parsed"])
        merged = merge(
            parsed, text, today=now.astimezone(self._zone).date()
        )
        payload["parsed"] = merged.model_dump(mode="json")
        updated = await self._pending.update_params(
            action.id, self._encrypt_payload(payload), now
        )
        if not updated:
            raise NoPendingProposalError(
                "La propuesta expiró mientras respondías; vuelve a pedirla."
            )
        return self._outcome_for(merged, action.id, now)

    async def confirm(
        self, session_id: str
    ) -> tuple[ReminderView, ToolEvidence]:
        now = self._clock()
        actions = await self._pending.find_pending(
            self._key_prefix(session_id), now
        )
        if not actions:
            raise NoPendingProposalError(
                "No hay una propuesta de recordatorio vigente que confirmar."
            )
        if len(actions) > 1:
            raise PendingProposalExistsError(
                "Hay más de una acción pendiente: el sí sería ambiguo."
            )
        action = actions[0]
        parsed = ParsedReminder.model_validate(
            self._decrypt_payload(action.params)["parsed"]
        )
        question, schedule = self._evaluate(parsed, now)
        if question is not None or schedule is None:
            raise ProposalNotConfirmableError(
                "La propuesta aún espera datos; no hay nada confirmable."
            )
        assert parsed.content is not None
        reminder_id = uuid.uuid4().hex
        row = self._build_row(
            reminder_id, parsed.content, schedule, action.idempotency_key, now
        )
        inserted = await self._reminders.confirm_insert(
            row,
            ReminderEventRow(
                reminder_id=reminder_id,
                event_kind=ReminderEventKind.CONFIRMED.value,
                occurrence_utc=schedule.first_fire_utc,
                occurred_at=now,
            ),
            action.id,
            now,
        )
        if not inserted:
            raise NoPendingProposalError(
                "La propuesta expiró o ya fue consumida; nada se creó."
            )
        # Libera el candado global (best-effort; el TTL lo cura si falla).
        await self._release_reservation(session_id, action.id)
        evidence = ToolEvidence(
            action_kind=ReminderActionKind.REMINDER_CREATED,
            action_id=reminder_id,
            status="ok",
            occurred_at=now,
        )
        return await self._view(reminder_id), evidence

    async def reject(self, session_id: str) -> None:
        now = self._clock()
        actions = await self._pending.find_pending(
            self._key_prefix(session_id), now
        )
        if not actions:
            raise NoPendingProposalError(
                "No hay una propuesta de recordatorio vigente que rechazar."
            )
        await self._pending.transition(
            actions[0].id, "pending", "cancelled", now
        )
        await self._release_reservation(session_id, actions[0].id)

    async def confirm_ref(
        self, session_id: str, action_id: str, expected_version: int
    ) -> RefConfirmResult:
        """Confirma una propuesta de recordatorio por referencia versionada
        (id + row_version). 'stale' si la propuesta viva no es la referenciada o
        cambió de versión (p. ej. tras fusionar una respuesta); 'incomplete' si
        aún faltan datos del horario. La autoridad es el WHERE atómico de
        `confirm_insert` con `expected_version`."""
        now = self._clock()
        actions = await self._pending.find_pending(
            self._key_prefix(session_id), now
        )
        action = next((a for a in actions if a.id == action_id), None)
        if action is None or action.row_version != expected_version:
            return RefConfirmResult(status="stale")
        parsed = ParsedReminder.model_validate(
            self._decrypt_payload(action.params)["parsed"]
        )
        question, schedule = self._evaluate(parsed, now)
        if question is not None or schedule is None:
            return RefConfirmResult(status="incomplete")
        assert parsed.content is not None
        reminder_id = uuid.uuid4().hex
        row = self._build_row(
            reminder_id, parsed.content, schedule, action.idempotency_key, now
        )
        inserted = await self._reminders.confirm_insert(
            row,
            ReminderEventRow(
                reminder_id=reminder_id,
                event_kind=ReminderEventKind.CONFIRMED.value,
                occurrence_utc=schedule.first_fire_utc,
                occurred_at=now,
            ),
            action.id,
            now,
            expected_version=expected_version,
        )
        if not inserted:
            return RefConfirmResult(status="stale")
        await self._release_reservation(session_id, action.id)
        evidence = ToolEvidence(
            action_kind=ReminderActionKind.REMINDER_CREATED,
            action_id=reminder_id,
            status="ok",
            occurred_at=now,
        )
        return RefConfirmResult(
            status="ok", view=await self._view(reminder_id), evidence=evidence
        )

    async def reject_ref(
        self, session_id: str, action_id: str, expected_version: int
    ) -> str:
        """Rechaza por referencia versionada. 'ok' si canceló; 'stale' si la
        propuesta viva no es la referenciada o cambió de versión."""
        now = self._clock()
        actions = await self._pending.find_pending(
            self._key_prefix(session_id), now
        )
        action = next((a for a in actions if a.id == action_id), None)
        if action is None or action.row_version != expected_version:
            return "stale"
        done = await self._pending.transition(
            action.id, "pending", "cancelled", now,
            expected_version=expected_version,
        )
        if not done:
            return "stale"
        await self._release_reservation(session_id, action.id)
        return "ok"

    # ------------------------------------------------------------------
    # Operaciones directas (CLI): listar, cancelar, completar, posponer,
    # editar con nueva confirmación e historial.
    # ------------------------------------------------------------------

    async def list_reminders(
        self, include_finished: bool = False
    ) -> list[ReminderView]:
        statuses = ("scheduled", "claimed", "delivered")
        if include_finished:
            statuses = statuses + ("completed", "cancelled", "failed")
        rows = await self._reminders.list_by_status(statuses)
        return [self._row_view(row) for row in rows]

    async def get_view(self, reminder_id: str) -> ReminderView:
        return await self._view(reminder_id)

    async def get_editable(
        self, reminder_id: str
    ) -> ReminderEditableView | None:
        """Reconstruye los campos ESTRUCTURADOS de un recordatorio para el editor
        Desktop (contenido + recurrencia + horario de pared local). None si no
        existe. Un one-shot ya disparado deja fecha/hora en None (se re-elige)."""
        row = await self._reminders.get(reminder_id)
        if row is None:
            return None
        content = self._crypto.decrypt(row.content_ciphertext).decode("utf-8")
        kind = RecurrenceKind(row.recurrence_kind)
        date_local: date | None = None
        time_local: time | None = None
        days: tuple[int, ...] = ()
        if kind is RecurrenceKind.ONCE:
            if row.next_fire_utc is not None:
                local = row.next_fire_utc.astimezone(self._zone)
                date_local = local.date()
                time_local = local.time().replace(second=0, microsecond=0)
        else:
            if row.time_local:
                hh, mm = row.time_local.split(":")
                time_local = time(int(hh), int(mm))
            if row.days_of_week:
                days = tuple(int(d) for d in row.days_of_week.split(","))
        return ReminderEditableView(
            content=content,
            kind=kind,
            date_local=date_local,
            time_local=time_local,
            days_of_week=days,
            day_of_month=row.day_of_month,
            interval_seconds=row.interval_seconds,
        )

    async def history(self, reminder_id: str) -> list[ReminderEventRow]:
        await self._view(reminder_id)  # valida existencia
        return await self._reminders.list_events(reminder_id)

    async def cancel(self, reminder_id: str) -> ToolEvidence:
        now = self._clock()
        done = await self._reminders.transition(
            reminder_id,
            ("scheduled", "delivered"),
            {
                "status": "cancelled",
                "next_fire_utc": None,
                "claimed_by": None,
                "lease_expires_utc": None,
                "updated_at": now,
            },
            ReminderEventRow(
                reminder_id=reminder_id,
                event_kind=ReminderEventKind.CANCELLED.value,
                occurred_at=now,
            ),
        )
        if not done:
            raise InvalidTransitionError(
                "El recordatorio no se pudo cancelar: no existe, ya terminó "
                "o está siendo notificado en este momento."
            )
        return ToolEvidence(
            action_kind=ReminderActionKind.REMINDER_CANCELLED,
            action_id=reminder_id,
            status="ok",
            occurred_at=now,
        )

    async def complete(self, reminder_id: str) -> ToolEvidence:
        now = self._clock()
        done = await self._reminders.transition(
            reminder_id,
            ("delivered", "scheduled"),
            {
                "status": "completed",
                "next_fire_utc": None,
                "updated_at": now,
            },
            ReminderEventRow(
                reminder_id=reminder_id,
                event_kind=ReminderEventKind.COMPLETED.value,
                occurred_at=now,
            ),
        )
        if not done:
            raise InvalidTransitionError(
                "El recordatorio no se pudo marcar como completado."
            )
        return ToolEvidence(
            action_kind=ReminderActionKind.REMINDER_COMPLETED,
            action_id=reminder_id,
            status="ok",
            occurred_at=now,
        )

    async def snooze(self, reminder_id: str, minutes: int) -> ToolEvidence:
        if minutes < 1:
            raise ReminderError("snooze requiere al menos 1 minuto.")
        now = self._clock()
        target = now + timedelta(minutes=minutes)
        done = await self._reminders.transition(
            reminder_id,
            ("delivered",),
            {
                "status": "scheduled",
                "next_fire_utc": target,
                "updated_at": now,
            },
            ReminderEventRow(
                reminder_id=reminder_id,
                event_kind=ReminderEventKind.SNOOZED.value,
                occurrence_utc=target,
                occurred_at=now,
            ),
        )
        if not done:
            raise InvalidTransitionError(
                "Solo un recordatorio ya notificado puede posponerse."
            )
        return ToolEvidence(
            action_kind=ReminderActionKind.REMINDER_SNOOZED,
            action_id=reminder_id,
            status="ok",
            occurred_at=now,
        )

    # ---- Operaciones por referencia versionada (interfaz Desktop) -------
    # Exigen id + row_version (+ conjunto de estados válidos) atómicamente. Una
    # referencia obsoleta NO muta la fila ni escribe eventos: devuelve
    # 'stale'|'obsolete'|'gone' para que la interfaz refresque.

    async def _diagnose_stale(
        self, reminder_id: str, expected_version: int
    ) -> str:
        row = await self._reminders.get(reminder_id)
        if row is None:
            return "gone"
        return "stale" if row.row_version != expected_version else "obsolete"

    async def complete_ref(
        self, reminder_id: str, expected_version: int
    ) -> str:
        now = self._clock()
        done = await self._reminders.transition(
            reminder_id,
            ("delivered", "scheduled"),
            {"status": "completed", "next_fire_utc": None, "updated_at": now},
            ReminderEventRow(
                reminder_id=reminder_id,
                event_kind=ReminderEventKind.COMPLETED.value,
                occurred_at=now,
            ),
            expected_version=expected_version,
        )
        return "ok" if done else await self._diagnose_stale(
            reminder_id, expected_version
        )

    async def cancel_ref(
        self, reminder_id: str, expected_version: int
    ) -> str:
        now = self._clock()
        done = await self._reminders.transition(
            reminder_id,
            ("scheduled", "delivered"),
            {
                "status": "cancelled",
                "next_fire_utc": None,
                "claimed_by": None,
                "lease_expires_utc": None,
                "updated_at": now,
            },
            ReminderEventRow(
                reminder_id=reminder_id,
                event_kind=ReminderEventKind.CANCELLED.value,
                occurred_at=now,
            ),
            expected_version=expected_version,
        )
        return "ok" if done else await self._diagnose_stale(
            reminder_id, expected_version
        )

    async def snooze_ref(
        self, reminder_id: str, minutes: int, expected_version: int
    ) -> str:
        if minutes < 1:
            raise ReminderError("snooze requiere al menos 1 minuto.")
        now = self._clock()
        target = now + timedelta(minutes=minutes)
        done = await self._reminders.transition(
            reminder_id,
            ("delivered",),
            {"status": "scheduled", "next_fire_utc": target, "updated_at": now},
            ReminderEventRow(
                reminder_id=reminder_id,
                event_kind=ReminderEventKind.SNOOZED.value,
                occurrence_utc=target,
                occurred_at=now,
            ),
            expected_version=expected_version,
        )
        return "ok" if done else await self._diagnose_stale(
            reminder_id, expected_version
        )

    def _preview_edit_from_parsed(
        self, parsed: ParsedReminder, now: datetime
    ) -> tuple[str, ...]:
        """Líneas de vista previa de una edición desde un `ParsedReminder`
        (ruta compartida por texto y estructurado). Incompleto → pregunta."""
        question, schedule = self._evaluate(parsed, now)
        if question is not None or schedule is None:
            raise ProposalIncompleteError(
                question or ProposalQuestion.NEEDS_TIME
            )
        assert parsed.content is not None
        return self._preview_lines(
            "Editar recordatorio", parsed.content, schedule
        )

    async def _apply_edit_from_parsed(
        self,
        reminder_id: str,
        parsed: ParsedReminder,
        now: datetime,
        expected_version: int | None = None,
    ) -> ToolEvidence | None:
        """Reemplazo atómico desde un `ParsedReminder` (ruta compartida). Con
        `expected_version`, el UPDATE del reemplazo exige `row_version` exacto.
        Devuelve la evidencia si aplicó, None si la precondición falló."""
        question, schedule = self._evaluate(parsed, now)
        if question is not None or schedule is None:
            raise ProposalIncompleteError(
                question or ProposalQuestion.NEEDS_TIME
            )
        assert parsed.content is not None
        new_id = uuid.uuid4().hex
        replacement = self._build_row(
            new_id, parsed.content, schedule, f"reminder:edit:{new_id}", now
        )
        done = await self._reminders.replace(
            reminder_id,
            ("scheduled", "delivered"),
            replacement,
            ReminderEventRow(
                reminder_id=reminder_id,
                event_kind=ReminderEventKind.EDITED.value,
                occurred_at=now,
            ),
            ReminderEventRow(
                reminder_id=new_id,
                event_kind=ReminderEventKind.CONFIRMED.value,
                occurrence_utc=schedule.first_fire_utc,
                occurred_at=now,
            ),
            expected_version=expected_version,
        )
        if not done:
            return None
        return ToolEvidence(
            action_kind=ReminderActionKind.REMINDER_EDITED,
            action_id=new_id,
            status="ok",
            occurred_at=now,
        )

    async def edit_preview(
        self, reminder_id: str, text: str
    ) -> tuple[str, ...]:
        """Vista previa de una edición TEXTUAL (CLI). Incompleto → pregunta."""
        await self._view(reminder_id)
        now = self._clock()
        parsed = parse(text, today=now.astimezone(self._zone).date())
        return self._preview_edit_from_parsed(parsed, now)

    async def edit_apply(
        self, reminder_id: str, text: str
    ) -> ToolEvidence:
        """Edición TEXTUAL confirmada (CLI): cancela el anterior y crea el nuevo
        en una transacción (confirmación ya otorgada por quien llama)."""
        now = self._clock()
        parsed = parse(text, today=now.astimezone(self._zone).date())
        evidence = await self._apply_edit_from_parsed(reminder_id, parsed, now)
        if evidence is None:
            raise InvalidTransitionError(
                "El recordatorio no se pudo editar: no existe, ya terminó "
                "o está siendo notificado en este momento."
            )
        return evidence

    async def edit_preview_structured(
        self, reminder_id: str, structured: StructuredReminderInput
    ) -> tuple[str, ...]:
        """Vista previa de una edición ESTRUCTURADA (Desktop). Converge con la
        ruta textual en `_evaluate`/`_preview_lines`."""
        await self._view(reminder_id)
        now = self._clock()
        parsed = self._parsed_from_structured(structured)
        return self._preview_edit_from_parsed(parsed, now)

    async def edit_apply_ref(
        self,
        reminder_id: str,
        expected_version: int,
        structured: StructuredReminderInput,
    ) -> str:
        """Edición ESTRUCTURADA por referencia versionada (Desktop). Valida
        id + `row_version` atómicamente en el mismo reemplazo. Devuelve
        'ok' | 'incomplete' | 'stale' | 'obsolete' | 'gone'; una referencia
        obsoleta NO muta nada."""
        now = self._clock()
        parsed = self._parsed_from_structured(structured)
        try:
            evidence = await self._apply_edit_from_parsed(
                reminder_id, parsed, now, expected_version=expected_version
            )
        except ProposalIncompleteError:
            return "incomplete"
        if evidence is not None:
            return "ok"
        return await self._diagnose_stale(reminder_id, expected_version)

    async def history_recent(self, limit: int = 50) -> list[ReminderView]:
        """Últimos recordatorios TERMINADOS (completed/cancelled/failed). El
        repositorio ordena y limita ANTES de descifrar: nunca se descifra todo
        el historial para recortarlo después."""
        rows = await self._reminders.list_terminal(limit)
        return [self._row_view(row) for row in rows]

    async def history_total(self) -> int:
        """Conteo TOTAL de terminados (SQL, sin descifrar contenido)."""
        return await self._reminders.count_terminal()

    async def list_active_page(
        self,
        *,
        now: datetime,
        limit: int,
        after: RecordatorioKeyset | None = None,
    ) -> ReminderActivePage:
        """Página del tablero ACTIVO por keyset (consolidación pre-voz).

        Las secciones se calculan en SQL con `now` y los límites de HOY en la
        zona real; quien pagina debe pasar el MISMO `now` (la referencia de la
        página anterior) en toda la secuencia para que ninguna fila cambie de
        sección entre páginas. Se descifra SOLO el contenido de la página."""
        ini, fin = self._limites_de_hoy(now)
        now_iso, ini_iso, fin_iso = (
            to_utc_iso(now), to_utc_iso(ini), to_utc_iso(fin)
        )
        filas, siguiente = await self._reminders.list_active_page(
            now_iso=now_iso,
            hoy_ini_iso=ini_iso,
            hoy_fin_iso=fin_iso,
            limit=limit,
            after=after,
        )
        conteos = await self._reminders.count_active_by_section(
            now_iso=now_iso, hoy_ini_iso=ini_iso, hoy_fin_iso=fin_iso
        )
        return ReminderActivePage(
            items=tuple((self._row_view(row), seccion) for row, seccion in filas),
            siguiente=siguiente,
            total=sum(conteos),
            conteos=conteos,
            referencia=now,
        )

    async def list_reminders_today(
        self, *, now: datetime, limit: int = LIMITE_HOY
    ) -> ReminderTodayList:
        """Recordatorios cuyo próximo disparo cae HOY (día local de `now`,
        vencidos del día incluidos), consultados ACOTADOS en SQL: descifra
        solo los del día, jamás todo el tablero activo."""
        ini, fin = self._limites_de_hoy(now)
        rows, total = await self._reminders.list_active_in_window(
            ini_iso=to_utc_iso(ini), fin_iso=to_utc_iso(fin), limit=limit
        )
        return ReminderTodayList(
            items=tuple(self._row_view(row) for row in rows), total=total
        )

    def _limites_de_hoy(self, now: datetime) -> tuple[datetime, datetime]:
        """[inicio, fin) del día LOCAL de `now` en UTC. Con zoneinfo, la
        medianoche local se resuelve también en días con cambio de horario
        (el día puede durar 23 o 25 h); la clasificación coincide con
        `next_fire_utc.astimezone(zona).date() == hoy`."""
        hoy = now.astimezone(self._zone).date()
        ini = datetime.combine(hoy, time.min, tzinfo=self._zone)
        fin = datetime.combine(hoy + timedelta(days=1), time.min, tzinfo=self._zone)
        return ini.astimezone(timezone.utc), fin.astimezone(timezone.utc)

    async def delivery_outcome(self) -> DeliveryOutcome:
        """Desenlace TIPADO del último intento de aviso (C9). Pasarela sin
        lógica sobre `last_delivery_outcome`: eleva el kind persistido al enum
        cerrado. No descifra, no transporta IDs ni contenido."""
        kind = await self._reminders.last_delivery_outcome()
        if kind is None:
            return DeliveryOutcome.SIN_EVENTOS
        if kind == ReminderEventKind.DELIVERY_FAILED.value:
            return DeliveryOutcome.NO_ACEPTADO
        return DeliveryOutcome.ACEPTADO

    # ------------------------------------------------------------------
    # Internos
    # ------------------------------------------------------------------

    def _outcome_for(
        self, parsed: ParsedReminder, action_id: str, now: datetime
    ) -> ProposalOutcome:
        question, schedule = self._evaluate(parsed, now)
        if question is not None or schedule is None:
            return ProposalOutcome(
                stage="question",
                question=question or ProposalQuestion.NEEDS_TIME,
                action_id=action_id,
            )
        assert parsed.content is not None
        return ProposalOutcome(
            stage="preview",
            preview_lines=self._preview_lines(
                "Crear recordatorio", parsed.content, schedule
            ),
            action_id=action_id,
        )

    def _evaluate(
        self, parsed: ParsedReminder, now: datetime
    ) -> tuple[ProposalQuestion | None, _Schedule | None]:
        for issue in parsed.issues:
            return _ISSUE_TO_QUESTION[issue], None

        if parsed.delta_seconds is not None:
            fire = now + timedelta(seconds=parsed.delta_seconds)
            return None, self._once_schedule(fire)

        kind = parsed.recurrence_kind
        if kind is None:
            assert parsed.date_local is not None
            assert parsed.time_local is not None
            naive = datetime.combine(parsed.date_local, parsed.time_local)
            fire, issue = wall_to_utc_strict(naive, self._zone)
            if issue is WallClockIssue.NONEXISTENT:
                return ProposalQuestion.DST_NONEXISTENT, None
            if issue is WallClockIssue.AMBIGUOUS:
                return ProposalQuestion.DST_AMBIGUOUS, None
            assert fire is not None
            if fire <= now:
                # Fecha u hora ya pasada: se pide corrección (decisión 4).
                return ProposalQuestion.PAST_DATETIME, None
            return None, self._once_schedule(fire)

        if kind is RecurrenceKind.INTERVAL:
            assert parsed.interval_seconds is not None
            recurrence = Recurrence(
                kind=RecurrenceKind.INTERVAL,
                interval_seconds=parsed.interval_seconds,
            )
            fire = now + timedelta(seconds=parsed.interval_seconds)
            return None, self._recurrence_schedule(recurrence, fire)

        assert parsed.time_local is not None
        time_str = parsed.time_local.strftime("%H:%M")
        if kind is RecurrenceKind.DAILY:
            recurrence = Recurrence(
                kind=RecurrenceKind.DAILY, time_local=time_str
            )
        elif kind is RecurrenceKind.WEEKLY:
            recurrence = Recurrence(
                kind=RecurrenceKind.WEEKLY,
                time_local=time_str,
                days_of_week=parsed.days_of_week,
            )
        else:
            assert kind is RecurrenceKind.MONTHLY
            assert parsed.day_of_month is not None
            recurrence = Recurrence(
                kind=RecurrenceKind.MONTHLY,
                time_local=time_str,
                day_of_month=parsed.day_of_month,
                # Default explícito (decisión 8); visible en la vista previa.
                monthly_policy=MonthlyPolicy.CLAMP_LAST_DAY,
            )
        first = next_occurrence(recurrence, now, self._zone)
        assert first is not None
        return None, self._recurrence_schedule(recurrence, first)

    def _once_schedule(self, fire_utc: datetime) -> _Schedule:
        return _Schedule(
            recurrence=Recurrence(kind=RecurrenceKind.ONCE),
            first_fire_utc=fire_utc,
            local_time=self._local_repr(fire_utc),
        )

    def _recurrence_schedule(
        self, recurrence: Recurrence, first_utc: datetime
    ) -> _Schedule:
        return _Schedule(
            recurrence=recurrence,
            first_fire_utc=first_utc,
            local_time=self._local_repr(first_utc),
        )

    def _local_repr(self, moment_utc: datetime) -> str:
        local = moment_utc.astimezone(self._zone)
        return local.strftime("%Y-%m-%d %H:%M")

    def _human_local(self, moment_utc: datetime) -> str:
        local = moment_utc.astimezone(self._zone)
        weekday = _WEEKDAY_ES[local.weekday()]
        month = _MONTH_ES[local.month - 1]
        return (
            f"{weekday} {local.day} de {month} de {local.year}, "
            f"{local:%H:%M}"
        )

    def _short_local(self, moment_utc: datetime) -> str:
        """Fecha corta local: «24 jul, 15:30». No sensible (solo tiempo)."""
        local = moment_utc.astimezone(self._zone)
        return f"{local.day} {_MONTH_ABBR_ES[local.month - 1]}, {local:%H:%M}"

    def _recurrence_text(self, recurrence: Recurrence) -> str:
        kind = recurrence.kind
        if kind is RecurrenceKind.ONCE:
            return "una sola vez"
        if kind is RecurrenceKind.DAILY:
            return f"todos los días a las {recurrence.time_local}"
        if kind is RecurrenceKind.WEEKLY:
            days = ", ".join(
                _WEEKDAY_ES[d] for d in recurrence.days_of_week
            )
            return f"cada {days} a las {recurrence.time_local}"
        if kind is RecurrenceKind.MONTHLY:
            return (
                f"cada mes el día {recurrence.day_of_month} a las "
                f"{recurrence.time_local}"
            )
        assert recurrence.interval_seconds is not None
        return f"cada {recurrence.interval_seconds // 60} minutos"

    def _preview_lines(
        self, operation: str, content: str, schedule: _Schedule
    ) -> tuple[str, ...]:
        recurrence = schedule.recurrence
        lines = [
            f"Operación: {operation}",
            f"Contenido: «{content}»",
            f"Primera vez: {self._human_local(schedule.first_fire_utc)}",
            f"Zona horaria: {self._timezone_name}",
            f"Recurrencia: {self._recurrence_text(recurrence)}",
        ]
        if recurrence.kind is RecurrenceKind.MONTHLY:
            assert recurrence.monthly_policy is not None
            if recurrence.monthly_policy is MonthlyPolicy.CLAMP_LAST_DAY:
                lines.append(
                    "Política mensual: si el mes no tiene ese día, se "
                    "recorre al último día del mes."
                )
            else:
                lines.append(
                    "Política mensual: si el mes no tiene ese día, ese mes "
                    "se omite."
                )
        if recurrence.kind in (
            RecurrenceKind.DAILY,
            RecurrenceKind.WEEKLY,
            RecurrenceKind.MONTHLY,
        ):
            lines.append(
                "Cambio de horario (DST): una hora inexistente se recorre "
                "al siguiente instante válido; una repetida usa su primera "
                "aparición."
            )
        if self._show_toast_content:
            lines.append(
                "Privacidad: el contenido SERÁ VISIBLE en las "
                "notificaciones del sistema."
            )
        else:
            lines.append(
                "Privacidad: la notificación no mostrará el contenido "
                "(dirá solo que tienes un recordatorio)."
            )
        lines.append(
            "Qué ocurrirá: se enviará una notificación del sistema en esta "
            "computadora; requiere que `python -m asuna scheduler` esté "
            "corriendo."
        )
        return tuple(lines)

    def _build_row(
        self,
        reminder_id: str,
        content: str,
        schedule: _Schedule,
        idempotency_key: str,
        now: datetime,
    ) -> ReminderRow:
        recurrence = schedule.recurrence
        return ReminderRow(
            id=reminder_id,
            content_ciphertext=self._crypto.encrypt(content.encode("utf-8")),
            timezone=self._timezone_name,
            local_time=schedule.local_time,
            recurrence_kind=recurrence.kind.value,
            time_local=recurrence.time_local,
            days_of_week=(
                ",".join(str(d) for d in recurrence.days_of_week) or None
            ),
            day_of_month=recurrence.day_of_month,
            monthly_policy=(
                recurrence.monthly_policy.value
                if recurrence.monthly_policy is not None
                else None
            ),
            interval_seconds=recurrence.interval_seconds,
            until_utc=recurrence.until_utc,
            next_fire_utc=schedule.first_fire_utc,
            status="scheduled",
            idempotency_key=idempotency_key,
            created_at=now,
            updated_at=now,
        )

    def _row_view(self, row: ReminderRow) -> ReminderView:
        content = self._crypto.decrypt(row.content_ciphertext).decode("utf-8")
        recurrence = self._row_recurrence(row)
        if row.next_fire_utc is not None:
            local_line = (
                f"{self._human_local(row.next_fire_utc)} "
                f"({row.timezone})"
            )
        else:
            local_line = f"{row.local_time} ({row.timezone})"
        return ReminderView(
            id=row.id,
            content=content,
            status=row.status,
            local_line=local_line,
            recurrence_line=self._recurrence_text(recurrence),
            updated_line=self._short_local(row.updated_at),
            next_fire_utc=row.next_fire_utc,
            attempt_count=row.attempt_count,
            row_version=row.row_version,
        )

    @staticmethod
    def _row_recurrence(row: ReminderRow) -> Recurrence:
        days = (
            tuple(int(d) for d in row.days_of_week.split(","))
            if row.days_of_week
            else ()
        )
        return Recurrence(
            kind=RecurrenceKind(row.recurrence_kind),
            time_local=row.time_local,
            days_of_week=days,
            day_of_month=row.day_of_month,
            monthly_policy=(
                MonthlyPolicy(row.monthly_policy)
                if row.monthly_policy
                else None
            ),
            interval_seconds=row.interval_seconds,
            until_utc=row.until_utc,
        )

    async def _view(self, reminder_id: str) -> ReminderView:
        row = await self._reminders.get(reminder_id)
        if row is None:
            raise ReminderNotFoundError(
                f"No existe el recordatorio {reminder_id}."
            )
        return self._row_view(row)
