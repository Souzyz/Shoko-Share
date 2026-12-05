"""Operación de restauración de ASUNA: restauración verificada del respaldo
MÁS invalidación obligatoria del contexto del owner.

Es el punto de entrada productivo para restaurar. Restaurar un respaldo viejo
puede revivir un recuerdo corregido u olvidado después; para que ese dato no
reaparezca por la vía de los turnos viejos de conversación, esta operación
SIEMPRE avanza el corte de contexto del owner al momento de la restauración
(ver `invalidate_context_after_restore`). Si la invalidación falla DESPUÉS de
instalar el respaldo, se reporta de forma honesta y fail-closed: la
restauración NO se presenta como completamente segura.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from asuna.core.memory.context_cutoff import invalidate_context_after_restore
from asuna.storage.backup import restore_database
from asuna.storage.db import Database
from asuna.storage.repos.context_cutoff import ContextCutoffRepo
from asuna.storage.timefmt import utc_now

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RestoreOutcome:
    """Resultado de la operación de restauración.

    `context_invalidated=False` con `restored=True` es el caso fail-closed: el
    respaldo quedó instalado pero el corte de contexto NO se avanzó, así que un
    dato corregido/olvidado podría reaparecer por el historial. Hay que
    reintentar la invalidación antes de usar ASUNA."""

    restored: bool
    context_invalidated: bool
    cutoff_at: datetime | None = None
    warning: str | None = None


_FAILCLOSED_WARNING = (
    "El respaldo se instaló, pero el contexto NO se invalidó: un dato "
    "corregido u olvidado podría reaparecer por el historial. Reintenta la "
    "invalidación antes de usar ASUNA."
)


async def restore_asuna(
    backup_path: Path,
    target: Path,
    owner_id: str,
    *,
    overwrite: bool = False,
    active_database: Database | None = None,
    now: datetime | None = None,
) -> RestoreOutcome:
    """Restaura `backup_path` en `target` (verificado) e invalida el contexto
    del owner. El avance del corte es OBLIGATORIO en este flujo.

    `restore_database` puede lanzar (integridad del respaldo, target abierto,
    destino ocupado): esos fallos ocurren ANTES de instalar nada y se propagan
    sin dejar estado a medias. Si la invalidación falla tras instalar el
    respaldo, se devuelve un `RestoreOutcome` honesto (fail-closed), no una
    excepción que oculte que el respaldo ya está en su sitio.

    Una cancelación exterior (`asyncio.CancelledError`) en la ventana entre
    instalar el respaldo y avanzar el corte NO interrumpe la invalidación:
    corre en una tarea PROTEGIDA (`asyncio.shield`) que se espera hasta el
    final —confirmando el cutoff y cerrando Database— antes de propagar la
    cancelación. Así nunca queda una base restaurada sin corte y sin aviso, ni
    tareas huérfanas."""
    moment = now if now is not None else utc_now()
    # 1. Restauración verificada a nivel de archivo (puede lanzar antes de
    #    tocar el target de forma irreversible).
    restore_database(
        backup_path, target, overwrite=overwrite, active_database=active_database
    )
    # 2. Invalidación OBLIGATORIA del contexto del owner sobre la base ya
    #    instalada, dentro de una tarea protegida contra cancelaciones.
    db = Database(target)

    async def _finalize() -> RestoreOutcome:
        # Invalidación + confirmación del cutoff + cierre de Database, todo
        # protegido: nunca deja el cierre a medias y jamás propaga un fallo
        # operativo como excepción (lo reporta fail-closed).
        try:
            await invalidate_context_after_restore(
                ContextCutoffRepo(db), owner_id, moment
            )
            cutoff = await ContextCutoffRepo(db).get(owner_id)
        except Exception as error:  # noqa: BLE001 - fail-closed honesto
            logger.error(
                "Restauración: el respaldo se instaló pero la invalidación de "
                "contexto falló (%s).",
                type(error).__name__,
            )
            return RestoreOutcome(
                restored=True, context_invalidated=False, cutoff_at=None,
                warning=_FAILCLOSED_WARNING,
            )
        finally:
            await db.close()
        return RestoreOutcome(
            restored=True, context_invalidated=True, cutoff_at=cutoff,
            warning=None,
        )

    task = asyncio.ensure_future(_finalize())
    cancelled: asyncio.CancelledError | None = None
    # Espera a que la finalización TERMINE aunque nos cancelen: `shield`
    # protege la tarea, la cancelación exterior se recuerda y se propaga AL
    # FINAL (tras cerrar Database). Un bucle absorbe cancelaciones repetidas
    # sin dejar la tarea huérfana.
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as exc:
            cancelled = exc
    outcome = task.result()
    if cancelled is not None:
        raise cancelled
    return outcome
