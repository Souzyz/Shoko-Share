"""SchedulerService: claims, leases, reintentos, catch-up y entrega.

Garantías (decisiones 3, 4, 7, 8 y 9 del usuario):
- UN solo claim concurrente por vencimiento (UPDATE condicional del repo;
  entre procesos lo serializa el candado de escritura de SQLite).
- Al-menos-una-vez: un proceso muerto tras el claim se recupera por lease
  vencido; jamás se pierde un recordatorio en silencio.
- Deduplicación persistente y VISIBLE: si la ocurrencia ya tiene
  `notification_submitted` registrado (crash después de aceptar el toast y
  del commit), se emite `duplicate_suppressed` y NO se notifica de nuevo.
  Ventana honesta de crash: si el proceso muere después de que Windows
  aceptó el toast pero ANTES del commit, el reintento puede repetir la
  notificación; el `occurrence_id` estable hace que el backend SUSTITUYA
  el toast anterior, minimizando el duplicado visible. Exactly-once para
  un efecto externo no transaccional NO se promete.
- El evento `notification_submitted` y el avance de `next_fire_utc` son
  UNA transacción (repo.submit_and_advance).
- Reintentos con backoff sin cambiar la ocurrencia: el fallo regresa el
  recordatorio a `scheduled` conservando su `next_fire_utc` original y
  usa `lease_expires_utc` como "no antes de" (el claim exige lease
  vencido). Intentos agotados: one-shot → `failed`; recurrente → registra
  el fallo y avanza.
- Catch-up tras apagón (decisión 7): se entrega SOLO la ocurrencia vencida
  más reciente (marcada atrasada) y las anteriores se agregan en UN evento
  `missed_skipped` con `missed_count`.
- Sin sleep por recordatorio (decisión 5/8): el loop consulta el próximo
  vencimiento y espera de forma cancelable con tope de sondeo.
- Privacidad: logs sin contenido; el cuerpo del toast respeta
  `show_content` (decisión 2).
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict

from asuna.core.reminders.models import (
    DuplicateSubmissionError,
    RecurrenceKind,
    ReminderEventKind,
)
from asuna.core.reminders.recurrence import fast_forward, next_occurrence
from asuna.core.reminders.service import ReminderService
from asuna.identidad import NOMBRE_PERSONAJE
from asuna.interfaces.notifications.base import (
    NotificationAdapter,
    NotificationView,
)
from asuna.security.crypto import FieldCrypto
from asuna.storage.repos.job_runs import JobRunsRepo
from asuna.storage.repos.reminders import (
    ReminderEventRow,
    ReminderRow,
    RemindersRepo,
)
from asuna.storage.timefmt import utc_now

logger = logging.getLogger(__name__)

# Cuerpos VISIBLES de la notificación (checkpoint Shoko): nombran al
# personaje. Los identificadores, IDs y contratos del scheduler siguen ASUNA.
GENERIC_BODY = f"Tienes un recordatorio de {NOMBRE_PERSONAJE}."
# Modo discreto atrasado (decisión 4): indica el atraso SIN revelar
# contenido, fecha ni hora.
GENERIC_LATE_BODY = f"Tienes un recordatorio atrasado de {NOMBRE_PERSONAJE}."
_LATE_THRESHOLD = timedelta(minutes=2)
_BACKOFF_BASE_S = 30
_BACKOFF_CAP_S = 600


class SchedulerPassResult(BaseModel):
    """Resultado tipado de una pasada. Sin contenido."""

    model_config = ConfigDict(frozen=True)

    recovered_leases: int = 0
    claimed: int = 0
    submitted: int = 0
    duplicates: int = 0
    failed_attempts: int = 0
    next_fire_utc: datetime | None = None


def pass_changed(result: "SchedulerPassResult") -> bool:
    """True si una pasada mutó estado real (leases recuperados, claims,
    entregas, duplicados registrados o fallos registrados). Una pasada
    completamente vacía devuelve False: el puente Desktop no emite entonces."""
    return bool(
        result.recovered_leases
        or result.claimed
        or result.submitted
        or result.duplicates
        or result.failed_attempts
    )


class SchedulerService:
    def __init__(
        self,
        reminders: RemindersRepo,
        job_runs: JobRunsRepo,
        crypto: FieldCrypto,
        adapter: NotificationAdapter,
        *,
        timezone_name: str,
        lease_seconds: int = 120,
        max_attempts: int = 5,
        poll_cap_s: float = 60.0,
        show_content: bool = False,
        worker_id: str | None = None,
        clock=None,
    ) -> None:
        self._reminders = reminders
        self._job_runs = job_runs
        self._crypto = crypto
        self._adapter = adapter
        self._zone = ZoneInfo(timezone_name)
        self._lease = timedelta(seconds=lease_seconds)
        self._max_attempts = max_attempts
        self._poll_cap_s = poll_cap_s
        self._show_content = show_content
        self._worker_id = worker_id or f"scheduler-{uuid.uuid4().hex[:8]}"
        self._clock = clock if clock is not None else utc_now

    async def run_once(self) -> SchedulerPassResult:
        """Una pasada completa: recuperación de leases, claim y entrega de
        todo lo vencido (incluido el catch-up tras un apagón)."""
        now = self._clock()
        run_id = await self._job_runs.start("scheduler_pass", now)
        try:
            recovered = await self._reminders.recover_expired_leases(now)
            claimed = submitted = duplicates = failed = 0
            for candidate in await self._reminders.due(now):
                claim = await self._reminders.claim(
                    candidate.id, self._worker_id, now, now + self._lease
                )
                if claim is None:
                    continue  # otro trabajador (u otra transición) ganó
                claimed += 1
                outcome = await self._process_claimed(claim, now)
                if outcome == "submitted":
                    submitted += 1
                elif outcome == "duplicate":
                    duplicates += 1
                else:
                    failed += 1
            result = SchedulerPassResult(
                recovered_leases=recovered,
                claimed=claimed,
                submitted=submitted,
                duplicates=duplicates,
                failed_attempts=failed,
                next_fire_utc=await self._reminders.min_next_fire(),
            )
        except asyncio.CancelledError:
            await self._job_runs.finish(
                run_id, False, self._clock(), "cancelled"
            )
            raise
        except Exception:
            await self._job_runs.finish(
                run_id, False, self._clock(), "error"
            )
            raise
        await self._job_runs.finish(run_id, True, self._clock())
        return result

    async def run_forever(self, stop_event: asyncio.Event, on_pass=None) -> None:
        """Loop cancelable: sin sleep por recordatorio; espera hasta el
        próximo vencimiento con tope de sondeo, despertable por stop.

        `on_pass(result)` (opcional) se invoca tras cada pasada SOLO si el stop
        no está puesto: así el puente Desktop no emite eventos tras el cierre. El
        callback JAMÁS transporta contenido y sus errores no rompen el loop."""
        while not stop_event.is_set():
            result = await self.run_once()
            if on_pass is not None and not stop_event.is_set():
                on_pass(result)
            now = self._clock()
            if result.next_fire_utc is None:
                delay = self._poll_cap_s
            else:
                pending = (result.next_fire_utc - now).total_seconds()
                delay = min(max(pending, 0.5), self._poll_cap_s)
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=delay)
            except TimeoutError:
                continue

    # ------------------------------------------------------------------

    async def _process_claimed(
        self, claim: ReminderRow, now: datetime
    ) -> str:
        assert claim.next_fire_utc is not None
        recurrence = ReminderService._row_recurrence(claim)
        if recurrence.kind is RecurrenceKind.ONCE:
            deliver = claim.next_fire_utc
            following: datetime | None = None
            skipped = 0
        else:
            deliver, following, skipped = fast_forward(
                recurrence, claim.next_fire_utc, now, self._zone
            )

        # NO se registra `missed_skipped` todavía: solo se sabrá cómo
        # terminó el intento al aceptar o al agotar reintentos, y entonces
        # se inserta UNA vez en la MISMA transacción del desenlace
        # (decisión 3). Un fallo temporal no debe dejar el conteo suelto.

        if await self._reminders.has_submission(claim.id, deliver):
            # Dedup visible: esta ocurrencia YA se registró (y su
            # missed_skipped con ella); no se notifica ni se recuenta.
            advanced = await self._advance_after(
                claim,
                recurrence.kind,
                following,
                now,
                ReminderEventRow(
                    reminder_id=claim.id,
                    event_kind=ReminderEventKind.DUPLICATE_SUPPRESSED.value,
                    occurrence_utc=deliver,
                    occurred_at=now,
                ),
            )
            if not advanced:
                logger.warning(
                    "Dedup sin avance en %s (carrera perdida)", claim.id
                )
            return "duplicate"

        view = self._build_view(claim, deliver, now)
        outcome = await self._adapter.notify(view)
        if outcome.accepted_by_backend:
            return await self._on_accepted(
                claim, recurrence.kind, deliver, following, now, skipped
            )
        return await self._on_failed(
            claim,
            recurrence.kind,
            deliver,
            following,
            now,
            outcome.error_kind.value if outcome.error_kind else "unknown",
            skipped,
        )

    def _missed_event(
        self, reminder_id: str, deliver: datetime, now: datetime, skipped: int
    ) -> tuple[ReminderEventRow, ...]:
        """UNA fila agregada por las ocurrencias omitidas (decisión 7), o
        ninguna. Viaja como evento extra de la transacción terminal."""
        if skipped <= 0:
            return ()
        return (
            ReminderEventRow(
                reminder_id=reminder_id,
                event_kind=ReminderEventKind.MISSED_SKIPPED.value,
                occurrence_utc=deliver,
                missed_count=skipped,
                occurred_at=now,
            ),
        )

    def _build_view(
        self, claim: ReminderRow, deliver: datetime, now: datetime
    ) -> NotificationView:
        is_late = now - deliver > _LATE_THRESHOLD
        if self._show_content:
            body = self._crypto.decrypt(claim.content_ciphertext).decode(
                "utf-8"
            )
            if is_late:
                local = deliver.astimezone(self._zone)
                body = f"(Atrasado: era para las {local:%H:%M}) {body}"
        else:
            # Decisión 4: modo discreto SIN contenido, fecha ni hora; solo
            # indica el atraso.
            body = GENERIC_LATE_BODY if is_late else GENERIC_BODY
        return NotificationView(
            title=NOMBRE_PERSONAJE,  # toda notificación presentada al usuario
            body=body,
            reminder_id=claim.id,
            occurrence_id=f"{claim.id}:{deliver.isoformat()}",
        )

    async def _on_accepted(
        self,
        claim: ReminderRow,
        kind: RecurrenceKind,
        deliver: datetime,
        following: datetime | None,
        now: datetime,
        skipped: int,
    ) -> str:
        updates = self._advance_updates(kind, following, now)
        try:
            # notification_submitted + missed_skipped agregado + avance, en
            # UNA transacción: exactamente una vez, o nada.
            done = await self._reminders.submit_and_advance(
                claim.id,
                deliver,
                updates,
                ReminderEventRow(
                    reminder_id=claim.id,
                    event_kind=(
                        ReminderEventKind.NOTIFICATION_SUBMITTED.value
                    ),
                    occurrence_utc=deliver,
                    occurred_at=now,
                ),
                extra_events=self._missed_event(
                    claim.id, deliver, now, skipped
                ),
            )
        except DuplicateSubmissionError:
            # Carrera extrema: alguien registró la misma ocurrencia entre
            # nuestro chequeo y el commit. La transacción se revirtió
            # entera (tampoco el missed_skipped); se traza el duplicado.
            await self._advance_after(
                claim,
                kind,
                following,
                now,
                ReminderEventRow(
                    reminder_id=claim.id,
                    event_kind=ReminderEventKind.DUPLICATE_SUPPRESSED.value,
                    occurrence_utc=deliver,
                    occurred_at=now,
                ),
            )
            return "duplicate"
        if not done:
            logger.warning(
                "Aceptada pero sin avance en %s (carrera perdida)", claim.id
            )
        return "submitted"

    async def _on_failed(
        self,
        claim: ReminderRow,
        kind: RecurrenceKind,
        deliver: datetime,
        following: datetime | None,
        now: datetime,
        error_kind: str,
        skipped: int,
    ) -> str:
        attempt = claim.attempt_count + 1
        if attempt < self._max_attempts:
            backoff = min(
                _BACKOFF_BASE_S * (2 ** (attempt - 1)), _BACKOFF_CAP_S
            )
            # Reintento SIN cambiar la ocurrencia: conserva next_fire_utc y
            # usa el lease como "no antes de" (el claim exige lease vencido).
            # Un fallo temporal NO registra missed_skipped (se recontaría en
            # el siguiente intento): solo el desenlace lo hace.
            await self._reminders.transition(
                claim.id,
                ("claimed",),
                {
                    "status": "scheduled",
                    "attempt_count": attempt,
                    "claimed_by": None,
                    "lease_expires_utc": now + timedelta(seconds=backoff),
                    "updated_at": now,
                },
                ReminderEventRow(
                    reminder_id=claim.id,
                    event_kind=ReminderEventKind.DELIVERY_FAILED.value,
                    occurrence_utc=claim.next_fire_utc,
                    detail_kind=error_kind,
                    occurred_at=now,
                ),
            )
            return "failed"
        # Intentos agotados: jamás en silencio. delivery_failed +
        # missed_skipped agregado + avance/failed, en UNA transacción.
        if kind is RecurrenceKind.ONCE:
            updates = {
                "status": "failed",
                "attempt_count": attempt,
                "claimed_by": None,
                "lease_expires_utc": None,
                "updated_at": now,
            }
        else:
            updates = self._advance_updates(kind, following, now)
            updates["attempt_count"] = 0
        await self._reminders.transition(
            claim.id,
            ("claimed",),
            updates,
            ReminderEventRow(
                reminder_id=claim.id,
                event_kind=ReminderEventKind.DELIVERY_FAILED.value,
                occurrence_utc=claim.next_fire_utc,
                detail_kind=f"exhausted:{error_kind}",
                occurred_at=now,
            ),
            extra_events=self._missed_event(claim.id, deliver, now, skipped),
        )
        return "failed"

    def _advance_updates(
        self,
        kind: RecurrenceKind,
        following: datetime | None,
        now: datetime,
    ) -> dict[str, object]:
        if kind is RecurrenceKind.ONCE:
            # 'delivered' = el backend aceptó la solicitud (semántica
            # honesta); el usuario lo completa o pospone después.
            return {
                "status": "delivered",
                "next_fire_utc": None,
                "claimed_by": None,
                "lease_expires_utc": None,
                "attempt_count": 0,
                "updated_at": now,
            }
        if following is None:
            return {
                "status": "completed",  # serie agotada (until)
                "next_fire_utc": None,
                "claimed_by": None,
                "lease_expires_utc": None,
                "attempt_count": 0,
                "updated_at": now,
            }
        return {
            "status": "scheduled",
            "next_fire_utc": following,
            "claimed_by": None,
            "lease_expires_utc": None,
            "attempt_count": 0,
            "updated_at": now,
        }

    async def _advance_after(
        self,
        claim: ReminderRow,
        kind: RecurrenceKind,
        following: datetime | None,
        now: datetime,
        event: ReminderEventRow,
    ) -> bool:
        return await self._reminders.transition(
            claim.id,
            ("claimed",),
            self._advance_updates(kind, following, now),
            event,
        )
