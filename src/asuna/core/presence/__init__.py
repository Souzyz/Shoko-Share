"""Presencia narrativa de Shoko (C11.1): modelo puro, sin efectos.

Importar este paquete no toca Qt, storage, proveedores, Persona ni
interfaces; no crea timers ni tareas. Contrato vinculante:
`ASUNA_C11_PRESENCIA_EMOCIONAL_v1.2.md` + addendum.
"""

from asuna.core.presence.copy import (
    COPY_POR_CLAVE,
    MODOS_POR_TONO,
    SIN_COPY,
    TONOS_AFECTIVOS,
    TONOS_NO_AFECTIVOS,
    componer_con_copy,
    copy_de,
    copy_para_turno,
    copy_reinicio_ok,
)
from asuna.core.presence.lexicon import detectar_senal
from asuna.core.presence.render import (
    ENCABEZADO_PRESENCIA,
    BloqueDePresencia,
    bloque_de_presencia,
    renderizar_presencia,
)
from asuna.core.presence.engine import (
    DECAIMIENTO_S,
    INACTIVIDAD_MAX_S,
    PERMANENCIA_MIN_S,
    PREOCUPACION_MAX_S,
    SENAL_A_MODO,
    aplicar_senal,
    avance_presencia,
    canonicalizar,
    copy_key_de,
    energia_de,
    estado_inicial,
    expresion_de,
    modo_objetivo_de,
    prosodia_de,
    valencia_de,
)
from asuna.core.presence.models import (
    INTENSIDAD_MAX,
    INTENSIDAD_MIN,
    Expresion,
    PresenceCopyKey,
    PresenceMode,
    PresenceOrigin,
    PresenceSignal,
    PresenceState,
    Prosodia,
    TurnTone,
)

__all__ = [
    "BloqueDePresencia",
    "COPY_POR_CLAVE",
    "DECAIMIENTO_S",
    "ENCABEZADO_PRESENCIA",
    "INACTIVIDAD_MAX_S",
    "INTENSIDAD_MAX",
    "INTENSIDAD_MIN",
    "MODOS_POR_TONO",
    "PERMANENCIA_MIN_S",
    "PREOCUPACION_MAX_S",
    "SENAL_A_MODO",
    "SIN_COPY",
    "TONOS_AFECTIVOS",
    "TONOS_NO_AFECTIVOS",
    "Expresion",
    "PresenceCopyKey",
    "PresenceMode",
    "PresenceOrigin",
    "PresenceSignal",
    "PresenceState",
    "Prosodia",
    "TurnTone",
    "aplicar_senal",
    "avance_presencia",
    "bloque_de_presencia",
    "canonicalizar",
    "componer_con_copy",
    "copy_de",
    "copy_key_de",
    "copy_para_turno",
    "copy_reinicio_ok",
    "detectar_senal",
    "energia_de",
    "estado_inicial",
    "expresion_de",
    "modo_objetivo_de",
    "prosodia_de",
    "renderizar_presencia",
    "valencia_de",
]
