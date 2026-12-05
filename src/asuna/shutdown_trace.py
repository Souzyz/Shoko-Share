"""Hitos DIAGNÓSTICOS del cierre coordinado (C10.7).

Instrumentación mínima y temporal para acotar en qué `await` exacto se
atasca el cierre del ejecutable congelado. NO es una corrección: no cambia
orden, semántica ni política del cierre; solo deja constancia.

Contrato de cada hito:

- Marcador CERRADO y constante: `shutdown.stage=<identificador>`, con
  identificadores de un conjunto fijo en minúsculas (`[a-z_.]`). Jamás
  transporta texto del usuario, rutas, IDs, claves, excepciones completas ni
  `repr` de objetos.
- Viaja por la infraestructura de logging EXISTENTE (logger hijo de `asuna`,
  con su redacción y su archivo rotativo). No crea un segundo log.
- Cada emisión VACÍA los handlers del logger `asuna` antes de devolver el
  control: si el proceso muere justo después, el hito ya está en el archivo
  (el marcador anterior a un `await` bloqueado queda persistido; el
  posterior, no).
- Nunca rompe el cierre: cualquier fallo del logging se ignora.
"""

from __future__ import annotations

import logging

# Logger hijo del raíz `asuna`: hereda nivel (INFO por defecto), handlers y
# redacción del logging real configurado en dos etapas.
_LOGGER_NAME = "asuna.shutdown"
_ROOT_NAME = "asuna"

PREFIJO = "shutdown.stage="


def hito(etapa: str) -> None:
    """Registra `shutdown.stage=<etapa>` y vacía los handlers al archivo.

    Sincrónico y sin `await`: puede llamarse entre dos awaits del cierre sin
    alterar el orden de ejecución. El vaciado explícito garantiza que el
    registro sobrevive aunque el proceso sea terminado inmediatamente
    después."""
    try:
        logging.getLogger(_LOGGER_NAME).info("shutdown.stage=%s", etapa)
        for handler in logging.getLogger(_ROOT_NAME).handlers:
            try:
                handler.flush()
            except Exception:  # noqa: BLE001 - el hito jamás rompe el cierre
                pass
    except Exception:  # noqa: BLE001 - el hito jamás rompe el cierre
        pass
