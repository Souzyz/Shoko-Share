"""Resultados tipados de los comandos. La interfaz nunca infiere éxito de un
texto: cada comando devuelve un estado enumerado y, cuando aplica, un DTO."""

from __future__ import annotations

import enum


class CommandStatus(str, enum.Enum):
    """Desenlace de un comando mutable.

    - OK: la operación se aplicó.
    - STALE: la referencia (id/versión) ya no coincide; la interfaz retira la
      tarjeta vieja y refresca. Nada mutó.
    - EXPIRED: la propuesta caducó por TTL. Nada mutó.
    - OBSOLETE: el estado (p. ej. de un recordatorio) cambió; refrescar. Nada mutó.
      Al confirmar una corrección de memoria: el recuerdo cambió de versión
      antes; la propuesta se consumió sin sobrescribirlo.
    - GONE: la entidad ya no existe. Al confirmar una corrección de memoria:
      el recuerdo se olvidó antes; la propuesta se consumió sin revivirlo.
    - REINFORCE_NEEDED: falta un segundo paso (confirmación reforzada / revelado
      de dato altamente sensible), con la versión esperada conservada.
    - DUPLICATE: la propuesta se consumió sin guardar ni corregir nada porque
      ya existe otro recuerdo igual; la interfaz retira la tarjeta.
    - INCOMPLETE: faltan datos para confirmar (p. ej. horario de recordatorio).
    - UNAVAILABLE: el comando no puede ejecutarse ahora (cierre en curso, sin
      clave maestra, capacidad deshabilitada).
    """

    OK = "ok"
    STALE = "stale"
    EXPIRED = "expired"
    OBSOLETE = "obsolete"
    GONE = "gone"
    REINFORCE_NEEDED = "reinforce_needed"
    INCOMPLETE = "incomplete"
    DUPLICATE = "duplicate"
    UNAVAILABLE = "unavailable"
