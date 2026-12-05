"""Referencias versionadas: el único vínculo entre un control de la interfaz y
una entidad del núcleo. Un botón nunca dispara `forget(id)` a ciegas; lleva una
referencia con versión que el núcleo valida de forma atómica. Todas son
inmutables y sin contenido sensible (solo identificadores, versiones y
metadatos seguros)."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict


class PendingActionRef(BaseModel):
    """Referencia a una propuesta pendiente (memoria o recordatorio). Confirmar
    o rechazar exige que la propuesta viva coincida en capacidad, sesión, id y
    versión; si cambió o expiró, el núcleo no muta y devuelve un resultado
    tipado stale/expired."""

    model_config = ConfigDict(frozen=True)

    capability_kind: Literal["memory", "reminder"]
    session_id: str
    action_id: str
    row_version: int
    action_kind: Literal["create", "correct"]


class CandidateRef(BaseModel):
    """Referencia versionada a un recuerdo activo. `sensitivity` y `category`
    son metadatos seguros (nunca el contenido). Se usa para revelar, olvidar o
    corregir condicionado a id + versión."""

    model_config = ConfigDict(frozen=True)

    memory_id: str
    row_version: int
    sensitivity: str
    category: str


class SelectionRef(BaseModel):
    """Referencia a una selección multi-paso persistida (resolución numerada,
    corrección u olvido). La transición se valida por id + versión de la
    selección y del candidato, de forma atómica."""

    model_config = ConfigDict(frozen=True)

    session_id: str
    selection_id: str
    selection_version: int
    operation: Literal["forget", "correct", "show"]
    stage: str


class ReminderRef(BaseModel):
    """Referencia versionada a un recordatorio. La transición se valida
    atómicamente por id + `row_version` (defensa ABA) y el conjunto de estados
    válido; `expected_status` es el que mostraba la tarjeta, para diagnosticar
    un estado ya cambiado como obsoleto y forzar refresco."""

    model_config = ConfigDict(frozen=True)

    reminder_id: str
    row_version: int
    expected_status: str
