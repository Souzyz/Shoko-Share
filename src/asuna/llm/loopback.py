"""Perímetro loopback del cerebro local (CL-3).

Una sola definición de «dirección loopback aceptable», compartida por la
configuración (`LocalSettings.base_url`) y por el proveedor local como
defensa en profundidad. La comprobación es PURAMENTE léxica: jamás resuelve
nombres (DNS) ni abre sockets, de modo que un nombre remoto que «resuelva»
a 127.0.0.1 (o al revés) no puede reinterpretarse como local. Solo se
aceptan literalmente `127.0.0.1`, `localhost` y `::1`.
"""

from __future__ import annotations

from urllib.parse import urlsplit

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


class LoopbackError(ValueError):
    """La URL no es un endpoint loopback aceptable."""


def validate_loopback_url(value: str) -> str:
    """Devuelve la URL limpia si es loopback estricta; si no, `LoopbackError`.

    Requisitos: esquema http/https, host literal de `LOOPBACK_HOSTS`, puerto
    opcional, sin credenciales, sin ruta (más allá de "/"), sin query ni
    fragmento. El mensaje de error nunca incluye credenciales."""
    cleaned = value.strip()
    rejection = LoopbackError(
        "Solo se aceptan endpoints loopback (http(s)://127.0.0.1, localhost "
        "o ::1, con puerto opcional y sin ruta, credenciales, query ni "
        "fragmento)."
    )
    try:
        parts = urlsplit(cleaned)
        _ = parts.port  # valida el puerto de forma temprana
        hostname = parts.hostname
    except ValueError as error:
        raise rejection from error
    if (
        parts.scheme not in ("http", "https")
        or hostname not in LOOPBACK_HOSTS
        or parts.username is not None
        or parts.password is not None
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
    ):
        raise rejection
    return cleaned


def is_loopback_url(value: str) -> bool:
    try:
        validate_loopback_url(value)
    except LoopbackError:
        return False
    return True
