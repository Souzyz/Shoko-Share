"""Silencio de sugerencias espontáneas, por propietario y sesión (M2-E).

Rechazar una sugerencia apaga las sugerencias espontáneas en esa sesión. No
basta con dejar de declarar la herramienta en turnos futuros: una respuesta
del proveedor ya en vuelo se declaró antes del rechazo y volvería con su
sugerencia. Por eso hay una **puerta** que protege a la vez la comprobación
tardía, la creación de la sugerencia y el establecimiento del silencio.

Propiedad y alcance:

- **uno por proceso**, no por instancia: varias `ConversationService` de un
  mismo proceso pueden atender la misma sesión, y un objeto por instancia no
  daría ninguna garantía. Por eso el módulo expone una instancia compartida y
  el servicio la usa salvo que se le inyecte otra (pruebas).
- **por `(owner_id, session_id)`**: otro propietario u otra sesión no se ven
  afectados.
- **monótono**: se enciende y no se apaga; se libera al terminar el proceso.
  No hay caducidad por tiempo ni por turnos, y **no se garantiza entre
  sesiones ni entre reinicios**.
- **entre procesos no alcanza**: con dos procesos sobre la misma base, el
  silencio de uno no llega al otro. Límite declarado, no resuelto aquí.

La puerta **nunca** se sostiene durante la inferencia: se toma después de que
el proveedor respondió y se suelta al terminar. Es un solo candado y no
anida con otros, así que no puede invertir un orden de bloqueos.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager


class SilencioDeSugerencias:
    """Estado en memoria: qué sesiones tienen apagadas las sugerencias."""

    def __init__(self) -> None:
        self._silenciadas: set[tuple[str, str]] = set()
        self._lock = asyncio.Lock()

    def silenciada(self, owner_id: str, session_id: str) -> bool:
        """Lectura barata, para decidir si se declara la herramienta. La
        decisión que importa se toma dentro de la puerta."""
        return (owner_id, session_id) in self._silenciadas

    @asynccontextmanager
    async def puerta(self, owner_id: str, session_id: str) -> AsyncIterator[bool]:
        """Sección crítica breve. Entrega `True` si en este instante la sesión
        NO está silenciada; quien la reciba puede crear la sugerencia sabiendo
        que un rechazo concurrente no puede colarse entre la comprobación y la
        creación, porque `silenciar` toma este mismo candado."""
        async with self._lock:
            yield (owner_id, session_id) not in self._silenciadas

    async def silenciar(self, owner_id: str, session_id: str) -> None:
        """Enciende el silencio tomando la puerta. No usar DENTRO de ella."""
        async with self._lock:
            self._silenciadas.add((owner_id, session_id))

    async def silenciar_bajo_puerta(self, owner_id: str, session_id: str) -> None:
        """Enciende el silencio SIN volver a tomar el candado: quien llama ya
        está dentro de `puerta`. Es lo que permite que rechazar y silenciar
        sean, para una respuesta en vuelo, una sola cosa."""
        self._silenciadas.add((owner_id, session_id))


# Instancia compartida del proceso. Inyectable solo para pruebas.
SILENCIO_DEL_PROCESO = SilencioDeSugerencias()
