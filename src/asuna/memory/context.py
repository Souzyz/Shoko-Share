"""Composición determinista del contexto de memoria working.

Produce el bloque de texto que el futuro gateway/orquestador antepondrá al
LLM junto con la persona. En este bloque NO se conecta a `LLMGateway`;
solo existe la función pura.

Contrato:
- Recibe únicamente recuerdos working no vencidos (los entrega
  `WorkingMemoryService.recent`); aun así descarta defensivamente lo que no
  sea working activo y vigente respecto de `now`.
- Orden estable y documentado: los recuerdos MÁS RECIENTES van primero en el
  bloque y tienen prioridad al aplicar el límite de caracteres (los más
  viejos se descartan primero).
- El límite `max_chars` aplica al bloque completo, encabezado incluido.
- El bloque declara explícitamente que es contexto temporal.
- Cada línea lleva solo categoría y contenido: sin IDs internos, rutas,
  timestamps completos ni metadatos innecesarios.
- No modifica los recuerdos (los modelos son congelados; aquí solo se leen).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from asuna.config.settings import MemorySettings
from asuna.storage.repos.memory_records import MemoryRecordRow
from asuna.storage.timefmt import utc_now

WORKING_CONTEXT_HEADER = (
    "## Contexto temporal (memoria working)\n"
    "Notas recientes y efímeras de las últimas horas; caducan solas y no "
    "son recuerdos permanentes. Las más recientes van primero."
)


@dataclass(frozen=True)
class WorkingSelection:
    """Qué se compuso y DE QUÉ registros salió.

    Antes, quien quería contar cuántas notas habían entrado buscaba su texto
    en el bloque ya compuesto. Con dos notas de igual contenido, la búsqueda
    encontraba las dos donde solo se había emitido una línea. La selección se
    declara aquí, donde se decide, y se identifica por el id del registro, no
    por su texto."""

    text: str
    included_ids: tuple[str, ...]
    valid_total: int


def select_working_context(
    records: Sequence[MemoryRecordRow],
    max_chars: int | None = None,
    now: datetime | None = None,
) -> WorkingSelection:
    """Compone el bloque y declara qué registros lo forman."""
    if max_chars is None:
        max_chars = MemorySettings().max_context_chars
    if max_chars <= 0:
        raise ValueError("max_chars debe ser positivo")
    moment = now if now is not None else utc_now()
    if moment.tzinfo is None:
        raise ValueError("now debe tener zona horaria")

    valid = [
        record
        for record in records
        if record.level == "working"
        and record.status == "active"
        and record.expires_at is not None
        and record.expires_at > moment
    ]
    # Más recientes primero; a igual fecha, desempate estable por id.
    valid.sort(key=lambda record: (record.created_at, record.id), reverse=True)
    if not valid:
        return WorkingSelection(text="", included_ids=(), valid_total=0)

    parts = [WORKING_CONTEXT_HEADER]
    used = len(WORKING_CONTEXT_HEADER)
    included: list[str] = []
    for record in valid:
        line = f"- ({record.category}) {record.content}"
        cost = len(line) + 1  # el salto de línea
        if used + cost > max_chars:
            break
        parts.append(line)
        included.append(record.id)
        used += cost
    if len(parts) == 1:
        return WorkingSelection(text="", included_ids=(), valid_total=len(valid))
    return WorkingSelection(text="\n".join(parts),
                            included_ids=tuple(included), valid_total=len(valid))


def compose_working_context(
    records: Sequence[MemoryRecordRow],
    max_chars: int | None = None,
    now: datetime | None = None,
) -> str:
    """Compone el bloque de contexto working. Devuelve "" si nada cabe.

    El límite viene de la configuración (`memory.max_context_chars`): quien
    llama pasa `settings.memory.max_context_chars`; omitirlo usa el valor por
    defecto configurado. Pasarlo explícitamente es para pruebas.

    Envoltorio de `select_working_context`: mismo texto, byte a byte.
    """
    return select_working_context(records, max_chars, now).text
