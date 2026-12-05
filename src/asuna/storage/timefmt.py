"""Conversión uniforme de fechas para almacenamiento.

Regla del documento de arquitectura (§K.4): todas las horas se guardan en
UTC. En la base viven como texto ISO 8601; en el código, como `datetime`
con zona horaria. Los `datetime` ingenuos (sin tzinfo) se rechazan para que
ninguna hora ambigua llegue a la base.
"""

from __future__ import annotations

from datetime import datetime, timezone


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def to_utc_iso(moment: datetime) -> str:
    """Convierte a texto ISO en UTC. Rechaza datetimes sin zona horaria."""
    if moment.tzinfo is None:
        raise ValueError(
            "Se requiere un datetime con zona horaria; los datetime ingenuos "
            "no se almacenan (todas las horas se guardan en UTC)."
        )
    return moment.astimezone(timezone.utc).isoformat()


def from_utc_iso(text: str) -> datetime:
    """Lee un texto ISO de la base y devuelve un datetime en UTC."""
    moment = datetime.fromisoformat(text)
    if moment.tzinfo is None:
        raise ValueError(f"Marca de tiempo sin zona horaria en la base: {text!r}")
    return moment.astimezone(timezone.utc)
