"""Sonda de disponibilidad del runtime local, SOLO para Diagnóstico.

Abre un socket TCP a la dirección loopback configurada y lo cierra: comprueba
únicamente que algo escucha ahí. NUNCA carga un modelo ni envía un prompt, y la
NUBE jamás se sondea (su disponibilidad se deriva de la última interacción
real). Timeout corto para no colgar la interfaz.
"""

from __future__ import annotations

import asyncio
from urllib.parse import urlsplit


async def probe_local_runtime(base_url: str, timeout_s: float = 1.0) -> str:
    """Devuelve 'activo' | 'apagado' | 'no_disponible'. Solo abre/cierra un
    socket: sin carga de modelo ni prompt."""
    parts = urlsplit(base_url)
    host = parts.hostname or "127.0.0.1"
    port = parts.port or 11434
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), timeout=timeout_s
        )
    except (asyncio.TimeoutError, TimeoutError):
        return "no_disponible"
    except (ConnectionRefusedError, OSError):
        return "apagado"
    writer.close()
    try:
        await writer.wait_closed()
    except OSError:
        pass
    return "activo"
