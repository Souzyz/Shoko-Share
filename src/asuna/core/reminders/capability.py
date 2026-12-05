"""ReminderCapability: la ruta conversacional determinista (decisión 13).

classify → capacidad disponible → parser determinista → propuesta →
confirmación → ReminderService → ToolEvidence → respuesta local segura.

Reglas:
- El LLM no participa en NINGÚN paso; el texto del usuario entra al parser y
  las respuestas son plantillas del núcleo (provider="core").
- "sí"/"ok"/"va" solo confirman cuando existe EXACTAMENTE una propuesta
  pendiente válida y no ambigua (decisión 6); una nueva intención de
  recordatorio no sustituye a la activa en silencio: se pide resolverla
  con palabras explícitas ("confirma"/"cancela").
- Las afirmaciones de creación en las respuestas están respaldadas por
  `ToolEvidence` real del servicio; sin evidencia, no se afirma nada
  (decisión 3). El post-guard del ScopeGuard sigue intacto para el texto
  del MODELO.
- Privacidad: nada de contenido en logs; las respuestas con contenido
  viven en el resultado tipado cuyo repr lo oculta.
"""

from __future__ import annotations

from collections.abc import Callable

from pydantic import BaseModel, ConfigDict

from asuna.core.reminders.models import ToolEvidence
from asuna.core.reminders.parser_es import normalize_token_text
from asuna.core.reminders.service import (
    NoPendingProposalError,
    PendingProposalExistsError,
    ProposalNotConfirmableError,
    ProposalOutcome,
    ProposalQuestion,
    ReminderService,
)

_CONFIRM_WORDS = frozenset(
    {"si", "confirmo", "confirma", "confirmalo", "dale", "ok", "okay", "va",
     "sale", "hazlo", "adelante", "claro", "yes"}
)
_REJECT_WORDS = frozenset(
    {"no", "cancela", "cancelalo", "cancelala", "rechazalo", "olvidalo",
     "descartalo", "nada"}
)

QUESTION_TEXTS: dict[ProposalQuestion, str] = {
    ProposalQuestion.NEEDS_CONTENT: (
        "Entendí que quieres un recordatorio, pero ¿de qué exactamente?"
    ),
    ProposalQuestion.NEEDS_DATE: "¿Para qué día lo quieres?",
    ProposalQuestion.NEEDS_TIME: "¿A qué hora te aviso?",
    ProposalQuestion.NEEDS_MERIDIEM: "¿De la mañana o de la noche?",
    ProposalQuestion.PAST_DATETIME: (
        "Esa fecha y hora ya pasaron; dime una en el futuro, porfa."
    ),
    ProposalQuestion.DST_NONEXISTENT: (
        "Esa hora no existirá ese día por el cambio de horario; dime otra "
        "hora, porfa."
    ),
    ProposalQuestion.DST_AMBIGUOUS: (
        "Esa hora ocurrirá dos veces ese día por el cambio de horario; "
        "mejor dime otra hora."
    ),
}

EXPIRED_TEXT = (
    "La propuesta anterior expiró (tenía 10 minutos); vuelve a pedirme el "
    "recordatorio, porfa."
)


class CapabilityReply(BaseModel):
    """Respuesta local segura de la capacidad. Repr sin contenido."""

    model_config = ConfigDict(frozen=True)

    text: str
    evidence: tuple[ToolEvidence, ...] = ()

    def __repr__(self) -> str:
        return f"CapabilityReply(evidence={len(self.evidence)})"

    def __str__(self) -> str:
        return self.__repr__()


class ReminderCapability:
    def __init__(
        self,
        service: ReminderService,
        is_reminder_intent: Callable[[str], bool],
    ) -> None:
        self._service = service
        # Inyectado por la composición (usa el ScopeGuard); la capacidad no
        # conoce al guard directamente.
        self._is_reminder_intent = is_reminder_intent

    async def has_pending(self, session_id: str) -> bool:
        return await self._service.pending_outcome(session_id) is not None

    async def handle_intent(
        self, session_id: str, subject_text: str
    ) -> CapabilityReply:
        """Nueva intención de recordatorio (ya clasificada por el guard)."""
        try:
            outcome = await self._service.propose(session_id, subject_text)
        except PendingProposalExistsError:
            pending = await self._service.pending_outcome(session_id)
            summary = self._pending_summary(pending)
            return CapabilityReply(
                text=(
                    "Ya hay una propuesta de recordatorio pendiente"
                    f"{summary}. Dime «confirma» para agendarla o "
                    "«cancela» para descartarla; después me pides el nuevo."
                )
            )
        return self._render_outcome(outcome)

    async def handle_followup(
        self, session_id: str, text: str
    ) -> CapabilityReply:
        """Turno del usuario mientras hay una propuesta activa en su sesión."""
        normalized = normalize_token_text(text)
        tokens = normalized.split()
        if self._matches(tokens, _CONFIRM_WORDS):
            return await self._confirm(session_id)
        if self._matches(tokens, _REJECT_WORDS):
            return await self._reject(session_id)
        if self._is_reminder_intent(text):
            pending = await self._service.pending_outcome(session_id)
            summary = self._pending_summary(pending)
            return CapabilityReply(
                text=(
                    "Ya hay una propuesta de recordatorio pendiente"
                    f"{summary}. Dime «confirma» para agendarla o "
                    "«cancela» para descartarla; después me pides el nuevo."
                )
            )
        try:
            outcome = await self._service.answer(session_id, text)
        except NoPendingProposalError:
            return CapabilityReply(text=EXPIRED_TEXT)
        return self._render_outcome(outcome)

    # ------------------------------------------------------------------

    async def _confirm(self, session_id: str) -> CapabilityReply:
        try:
            view, evidence = await self._service.confirm(session_id)
        except ProposalNotConfirmableError:
            outcome = await self._service.pending_outcome(session_id)
            if outcome is None:
                return CapabilityReply(text=EXPIRED_TEXT)
            return self._render_outcome(outcome)
        except NoPendingProposalError:
            return CapabilityReply(text=EXPIRED_TEXT)
        # Afirmación respaldada por evidencia real (decisión 3): se afirma
        # exactamente la operación del action_kind, nada más.
        return CapabilityReply(
            text=(
                f"Listo, el usuario: creé el recordatorio «{view.content}» — "
                f"{view.local_line}. La notificación llegará si "
                "`python -m asuna scheduler` está corriendo. "
                f"(id {view.id[:8]})"
            ),
            evidence=(evidence,),
        )

    async def _reject(self, session_id: str) -> CapabilityReply:
        try:
            await self._service.reject(session_id)
        except NoPendingProposalError:
            return CapabilityReply(text=EXPIRED_TEXT)
        return CapabilityReply(
            text="Va: descarté la propuesta. Nada quedó guardado ni agendado."
        )

    def _render_outcome(self, outcome: ProposalOutcome) -> CapabilityReply:
        if outcome.stage == "question":
            assert outcome.question is not None
            return CapabilityReply(text=QUESTION_TEXTS[outcome.question])
        lines = "\n".join(outcome.preview_lines)
        return CapabilityReply(
            text=f"{lines}\n¿Confirmas? (sí / no / o dime qué ajusto)"
        )

    def _pending_summary(self, pending: ProposalOutcome | None) -> str:
        if pending is None or pending.stage != "preview":
            return ""
        for line in pending.preview_lines:
            if line.startswith("Contenido: "):
                return f" ({line.removeprefix('Contenido: ')})"
        return ""

    @staticmethod
    def _matches(tokens: list[str], words: frozenset[str]) -> bool:
        # Estricto (decisión 6): una o dos palabras y la primera decide.
        return 0 < len(tokens) <= 2 and tokens[0] in words
