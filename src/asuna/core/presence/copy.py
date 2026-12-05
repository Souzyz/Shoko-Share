"""Copy local de presencia (Anexo B de v1.2 + addendum §6-7). C11.6-A.

Tabla INMUTABLE y EXHAUSTIVA por `PresenceCopyKey` con los textos exactos
aprobados por el usuario, y una API pura y tipada para resolver copy por turno.

- La autorización depende de la MATRIZ CERRADA del addendum §6: el copy del
  modo solo aparece cuando el `TurnTone` del turno pertenece a la familia
  correspondiente. La regla antigua «intensidad ≥ 2» está RETIRADA.
- `CALMA` nunca tiene copy; ante incompatibilidad o duda, sin copy.
- `REINICIO_OK` es una respuesta operacional independiente: jamás se deriva
  de modo o intensidad; solo la ruta local de reinicio la emite.
- `TurnTone` jamás se infiere del contenido de una respuesta: el consumidor
  lo deriva del tipo cerrado de ruta y de evidencia tipada. Aquí no hay NLP
  ni substrings.

Esta tabla no recibe ni guarda texto del usuario, respuesta del proveedor,
recuerdos, razones ni estado mutable. Sin Qt, storage, providers, Persona ni
interfaces; sin logging.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType

from asuna.core.presence.engine import canonicalizar, copy_key_de
from asuna.core.presence.models import PresenceCopyKey, PresenceMode, TurnTone

SIN_COPY = ""

# Textos exactos vinculantes (Anexo B con las dos precisiones del addendum
# §7: «conque» junto y «Listo. Seguimos con calma.»).
COPY_POR_CLAVE: Mapping[PresenceCopyKey, str] = MappingProxyType(
    {
        PresenceCopyKey.CALMA: SIN_COPY,
        PresenceCopyKey.ALEGRIA_SUAVE: "Me alegra.",
        PresenceCopyKey.ENTUSIASMO: "Esto me emociona, el usuario.",
        PresenceCopyKey.TERNURA: "Vamos con calma.",
        PresenceCopyKey.PREOCUPACION: "Me preocupa un poco.",
        PresenceCopyKey.CONCENTRACION: "Sigo el hilo.",
        PresenceCopyKey.JUEGO: "Ah, conque esas tenemos.",
        PresenceCopyKey.RECUPERACION: "Bajemos el ritmo un momento.",
        PresenceCopyKey.REINICIO_OK: "Listo. Seguimos con calma.",
    }
)

# Matriz cerrada del addendum §6: qué modos habilita cada TurnTone. Los seis
# tonos no afectivos no habilitan ninguno (sin prefijo por defecto).
MODOS_POR_TONO: Mapping[TurnTone, frozenset[PresenceMode]] = MappingProxyType(
    {
        TurnTone.CELEBRA: frozenset(
            {PresenceMode.ALEGRIA_SUAVE, PresenceMode.ENTUSIASMO}
        ),
        TurnTone.ACOMPANA: frozenset(
            {
                PresenceMode.TERNURA,
                PresenceMode.PREOCUPACION_SERENA,
                PresenceMode.RECUPERACION,
            }
        ),
        TurnTone.ENFOCA: frozenset({PresenceMode.CONCENTRACION}),
        TurnTone.JUGUETEA: frozenset({PresenceMode.JUEGO}),
        TurnTone.INFORMA: frozenset(),
        TurnTone.CONFIRMA: frozenset(),
        TurnTone.ERROR: frozenset(),
        TurnTone.RECHAZA: frozenset(),
        TurnTone.GUARDA: frozenset(),
        TurnTone.CIERRE: frozenset(),
    }
)

TONOS_AFECTIVOS: frozenset[TurnTone] = frozenset(
    tono for tono, modos in MODOS_POR_TONO.items() if modos
)
TONOS_NO_AFECTIVOS: frozenset[TurnTone] = frozenset(TurnTone) - TONOS_AFECTIVOS


def _verificar_exhaustividad() -> None:
    """Las dos tablas cubren sus enums completos; fallo cerrado al importar
    (no `assert`: sobrevive a `-O`)."""
    if frozenset(COPY_POR_CLAVE) != frozenset(PresenceCopyKey):
        raise RuntimeError("COPY_POR_CLAVE no es exhaustiva por PresenceCopyKey")
    if frozenset(MODOS_POR_TONO) != frozenset(TurnTone):
        raise RuntimeError("MODOS_POR_TONO no es exhaustiva por TurnTone")


_verificar_exhaustividad()


def copy_de(clave: PresenceCopyKey) -> str:
    """Texto exacto de una clave. Tipo equivocado ⇒ TypeError, nunca
    coerción silenciosa."""
    if not isinstance(clave, PresenceCopyKey):
        raise TypeError("copy_de exige un PresenceCopyKey")
    return COPY_POR_CLAVE[clave]


def copy_para_turno(modo: PresenceMode, intensidad: int, tono: TurnTone) -> str:
    """Copy autorizado para un turno, o `SIN_COPY`.

    Pura: (modo, intensidad, tono) ⇒ texto. Autoriza SOLO si el estado es
    canónico, el modo no es calma y el tono habilita ese modo (matriz
    cerrada). Cualquier incompatibilidad o duda ⇒ sin copy. Nunca devuelve
    `REINICIO_OK`: es operacional, no derivable del estado."""
    if not isinstance(modo, PresenceMode):
        raise TypeError("copy_para_turno exige un PresenceMode")
    if isinstance(intensidad, bool) or not isinstance(intensidad, int):
        raise TypeError("copy_para_turno exige una intensidad entera")
    if not isinstance(tono, TurnTone):
        raise TypeError("copy_para_turno exige un TurnTone")
    if canonicalizar(modo, intensidad) != (modo, intensidad):
        return SIN_COPY
    if modo is PresenceMode.CALMA:
        return SIN_COPY
    if modo not in MODOS_POR_TONO[tono]:
        return SIN_COPY
    clave = copy_key_de(modo)
    if clave is PresenceCopyKey.REINICIO_OK:  # defensa: no derivable
        return SIN_COPY
    return COPY_POR_CLAVE[clave]


def copy_reinicio_ok() -> str:
    """Confirmación operacional del intent de reinicio (independiente del
    estado; la emite únicamente la ruta local de reinicio)."""
    return COPY_POR_CLAVE[PresenceCopyKey.REINICIO_OK]


def componer_con_copy(copy: str, cuerpo: str) -> str:
    """Compone `copy` + un solo espacio + `cuerpo`, sin duplicar el prefijo.

    Solo acepta copy APROBADO (un valor de la tabla, incluido el vacío):
    ningún texto libre puede colarse como prefijo. Si el cuerpo ya empieza
    por ese copy, se devuelve intacto (jamás dos prefijos)."""
    if not isinstance(copy, str) or not isinstance(cuerpo, str):
        raise TypeError("componer_con_copy exige textos")
    if copy not in COPY_POR_CLAVE.values():
        raise ValueError("solo se compone copy aprobado de la tabla")
    if not copy:
        return cuerpo
    if not cuerpo.strip():
        return copy
    if cuerpo == copy or cuerpo.startswith(copy + " "):
        return cuerpo
    return f"{copy} {cuerpo}"
