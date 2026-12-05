"""Estado runtime del Desktop para la superficie Estado (C9).

Enums CERRADOS + puerto tipado. La fuente de verdad es el `DesktopLifecycle`
(implementación estructural del Protocol): la fachada TRANSPORTA estos
valores y compone `avisos` con la evidencia persistida; jamás los infiere de
texto, excepciones, nombres de clase, `getattr` ni «runner no None». Una
fuente muda o rota produce los valores «desconocido» (fail-closed), nunca un
default optimista.
"""

from __future__ import annotations

import enum
from typing import Protocol


class VigilanciaEstado(str, enum.Enum):
    """Vigilancia de recordatorios (la tarea del scheduler in-process).

    - ACTIVA: la tarea fue creada y sigue viva.
    - DETENIDA: la tarea terminó o fue cancelada SIN que se pidiera parar.
    - DESCONOCIDA: arranque/cierre en curso o sin fuente válida.
    """

    ACTIVA = "activa"
    DETENIDA = "detenida"
    DESCONOCIDA = "desconocida"


class AvisosBackend(str, enum.Enum):
    """Lo que el lifecycle puede DEMOSTRAR del backend de notificaciones.

    - CONFIGURADO: el runner declaró explícitamente que construyó su
      adaptador. Jamás afirma que una notificación aparezca o se entregue.
    - DESCONOCIDO: lifecycle/backend todavía no disponible (arranque, cierre,
      arranque incompleto o runner que no lo declara).
    """

    CONFIGURADO = "configurado"
    DESCONOCIDO = "desconocido"


class AvisosEstado(str, enum.Enum):
    """Lo que ve Desktop: composición de backend demostrado + evidencia
    persistida del último intento. Nunca afirma entrega física ni lectura."""

    PREPARADOS = "preparados"
    ULTIMO_INTENTO_NO_ACEPTADO = "ultimo_intento_no_aceptado"
    DESCONOCIDOS = "desconocidos"


class StatusCompleteness(str, enum.Enum):
    """Integridad de la lectura de estado. PARCIAL SOLO cuando una fuente que
    debería responder no respondió (backend configurado pero la consulta
    persistida falló, o el servicio de recordatorios está ausente).
    `DESCONOCIDOS` por sí solo es un estado NORMAL (aún sin evidencia), no
    parcialidad. Un fallo de presupuesto NO produce lectura parcial: la carga
    completa falla (el presupuesto es atómico)."""

    COMPLETO = "completo"
    PARCIAL = "parcial"


class RuntimeStatusSource(Protocol):
    """Puerto tipado del runtime Desktop (lo implementa DesktopLifecycle).
    Lecturas SÍNCRONAS puras del estado en memoria: cero I/O, cero sondas."""

    def vigilancia_estado(self) -> VigilanciaEstado: ...

    def avisos_backend(self) -> AvisosBackend: ...
