"""Frontera tipada de presentación (C3, Interfaz Desktop MVP).

Traduce entre la interfaz (Qt u otro cliente futuro) y el núcleo determinista
mediante Queries de solo lectura, Commands mutables con referencias
versionadas, Eventos reactivos y DTOs seguros para presentación. Esta capa:

- NUNCA accede a SQLite directamente ni inventa estado.
- NUNCA duplica reglas de dominio (la autoridad es el núcleo auditado).
- NUNCA envía lexemas sintéticos al parser: los comandos llevan
  identificadores y versiones y se validan de forma atómica en el núcleo.
- Es agnóstica del framework: no importa Qt.
"""

from __future__ import annotations

from asuna.interfaces.presentation.facade import PresentationFacade
from asuna.interfaces.presentation.refs import (
    CandidateRef,
    PendingActionRef,
    ReminderRef,
    SelectionRef,
)
from asuna.interfaces.presentation.results import CommandStatus

__all__ = [
    "PresentationFacade",
    "CandidateRef",
    "PendingActionRef",
    "ReminderRef",
    "SelectionRef",
    "CommandStatus",
]
