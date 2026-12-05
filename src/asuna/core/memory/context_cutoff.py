"""Aplicación pura del corte de contexto. Determinista, sin proveedor: los
turnos y recuerdos working anteriores al corte dejan de ensamblarse. No
reescribe ni descifra nada histórico: solo filtra por fecha.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime

from asuna.core.session import SessionSnapshot, SessionTurn
from asuna.storage.repos.context_cutoff import ContextCutoffRepo
from asuna.storage.repos.memory_records import MemoryRecordRow


async def invalidate_context_after_restore(
    cutoff_repo: ContextCutoffRepo, owner_id: str, at: datetime
) -> None:
    """Invalida el contexto conversacional antiguo tras una restauración.

    Una restauración reinstala TODA la base como una instantánea coherente del
    respaldo (turnos, recuerdos, corte, reservas). Para que un dato que fue
    corregido u olvidado DESPUÉS del respaldo no reaparezca por la vía de los
    turnos viejos de conversación, al restaurar se AVANZA el corte de contexto
    del owner al momento de la restauración: ningún turno anterior (todos lo
    son, por definición, tras reinstalar una instantánea previa) se vuelve a
    ensamblar hacia el proveedor. La conversación permanece en SQLite para
    auditoría; lo único que cambia es lo que se ENVÍA. A partir de ahí ASUNA se
    apoya en el conjunto de recuerdos restaurado (coherente como en el
    respaldo), no en un historial de chat que podría contradecirlo.

    El corte es GLOBAL por owner (`context_cutoffs.owner_id` es la PK), así que
    esta invalidación cubre TODAS las sesiones de ese owner de una vez.
    """
    await cutoff_repo.advance(owner_id, at)


def turns_after_cutoff(
    turns: Sequence[SessionTurn], cutoff: datetime | None
) -> list[SessionTurn]:
    """Turnos estrictamente posteriores al corte (todos si no hay corte)."""
    if cutoff is None:
        return list(turns)
    return [turn for turn in turns if turn.at > cutoff]


def snapshot_after_cutoff(
    snapshot: SessionSnapshot, cutoff: datetime | None
) -> SessionSnapshot:
    """Instantánea de sesión con los turnos posteriores al corte. El resumen
    se descarta cuando hay corte (podría contener lo olvidado): la
    conversación en SQLite queda intacta; solo cambia lo que se ENVÍA."""
    if cutoff is None:
        return snapshot
    return SessionSnapshot(
        session_id=snapshot.session_id,
        summary="",  # el resumen previo pudo resumir lo olvidado: no se envía
        turns=tuple(turns_after_cutoff(snapshot.turns, cutoff)),
        updated_at=snapshot.updated_at,
    )



def snapshot_without_context(snapshot: SessionSnapshot) -> SessionSnapshot:
    """Instantánea SIN historial ni resumen, para un turno que no puede
    certificar su contexto precargado (la revisión de invalidación cambió
    mientras se preparaba). Solo afecta a lo que se ENVÍA en ese turno: la
    conversación guardada en SQLite no se toca."""
    return SessionSnapshot(
        session_id=snapshot.session_id,
        summary="",
        turns=(),
        updated_at=snapshot.updated_at,
    )


def working_after_cutoff(
    records: Sequence[MemoryRecordRow], cutoff: datetime | None
) -> list[MemoryRecordRow]:
    """Recuerdos working posteriores al corte (invalida los anteriores)."""
    if cutoff is None:
        return list(records)
    return [record for record in records if record.created_at > cutoff]
