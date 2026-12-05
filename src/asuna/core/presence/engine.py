"""Motor puro de presencia (C11.1, contrato v1.2+addendum).

Funciones PURAS y TOTALES: reloj/instante siempre explícito (jamás el reloj
global — lección de la bomba de fecha), sin timers, sin tareas, sin I/O y
sin persistencia. El decaimiento y las expiraciones se evalúan de forma
PEREZOSA al leer (Anexo E.9): este módulo no introduce ni un punto de
cuelgue en el cierre coordinado.

Fail-closed (v1.2 §2.3): una entrada inválida (instante naïve) no lanza en
las funciones de transición — degrada a `calma/0`, el estado seguro. Los
umbrales parten de v1.2 §2.2. La revisión de uso real de 2026-09-13 acorta
la permanencia y permite la primera señal desde calma inicial, a petición
del usuario de hacer más expresivos la conversación y el avatar.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from types import MappingProxyType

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
)

# Umbrales: v1.2 §2.2 más el ajuste expresivo de 2026-09-13.
DECAIMIENTO_S = 600.0        # un escalón de intensidad por cada 600 s sin señal
# Ajuste de uso real autorizado por el usuario (2026-09-13): una conversación no
# debe esperar un minuto para reflejar el tono. Conserva histéresis breve.
PERMANENCIA_MIN_S = 6.0
PREOCUPACION_MAX_S = 1800.0  # preocupación expira ≤1800 s tras ENTRAR al modo
INACTIVIDAD_MAX_S = 7200.0   # sin turno aceptado en 2 h → calma/0

# Señal → modo objetivo (v1.2 §3.1 + addendum §§2-3). Cerrada e INMUTABLE:
# todas las tablas del módulo son MappingProxyType — mutar lanza TypeError y
# ninguna referencia mutable se filtra (auditoría C11.1, defecto 5).
SENAL_A_MODO: Mapping[PresenceSignal, PresenceMode] = MappingProxyType({
    PresenceSignal.LOGRO: PresenceMode.ENTUSIASMO,
    PresenceSignal.CANSANCIO: PresenceMode.TERNURA,
    PresenceSignal.FRUSTRACION: PresenceMode.PREOCUPACION_SERENA,
    PresenceSignal.PETICION_DE_JUEGO: PresenceMode.JUEGO,
    PresenceSignal.PETICION_DE_ENFOQUE: PresenceMode.CONCENTRACION,
    PresenceSignal.PETICION_DE_PAUSA: PresenceMode.RECUPERACION,
    PresenceSignal.ACCION_CONFIRMADA: PresenceMode.ALEGRIA_SUAVE,
})

# Señales que CIERRAN a calma/0 de inmediato, saltándose la permanencia
# (v1.2 §2.4 + addendum §5): bajar siempre es forzable; subir nunca.
_SENALES_DE_CALMA: Mapping[PresenceSignal, PresenceOrigin] = MappingProxyType({
    PresenceSignal.RESOLUCION: PresenceOrigin.RESOLUCION,
    PresenceSignal.BAJADA_SOLICITADA: PresenceOrigin.RESOLUCION,
    PresenceSignal.REINICIO: PresenceOrigin.REINICIO,
})

# --- Tablas de derivación por modo (Anexo A; fijas, no campos libres) ------

_VALENCIA: Mapping[PresenceMode, int] = MappingProxyType({
    PresenceMode.CALMA: 0,
    PresenceMode.ALEGRIA_SUAVE: 1,
    PresenceMode.ENTUSIASMO: 1,
    PresenceMode.TERNURA: 1,
    PresenceMode.PREOCUPACION_SERENA: -1,
    PresenceMode.CONCENTRACION: 0,
    PresenceMode.JUEGO: 1,
    PresenceMode.RECUPERACION: 0,
})

_ENERGIA: Mapping[PresenceMode, int] = MappingProxyType({
    PresenceMode.CALMA: 1,
    PresenceMode.ALEGRIA_SUAVE: 1,
    PresenceMode.ENTUSIASMO: 2,
    PresenceMode.TERNURA: 0,
    PresenceMode.PREOCUPACION_SERENA: 1,
    PresenceMode.CONCENTRACION: 2,
    PresenceMode.JUEGO: 2,
    PresenceMode.RECUPERACION: 0,
})

_EXPRESION: Mapping[PresenceMode, Expresion] = MappingProxyType({
    PresenceMode.CALMA: Expresion.NEUTRAL_SERENA,
    PresenceMode.ALEGRIA_SUAVE: Expresion.SONRISA_LEVE,
    PresenceMode.ENTUSIASMO: Expresion.SONRISA_AMPLIA,
    PresenceMode.TERNURA: Expresion.MIRADA_SUAVE,
    PresenceMode.PREOCUPACION_SERENA: Expresion.CENO_SUAVE,
    PresenceMode.CONCENTRACION: Expresion.MIRADA_ATENTA,
    PresenceMode.JUEGO: Expresion.BRILLO_TRAVIESO,
    PresenceMode.RECUPERACION: Expresion.PARPADOS_SUAVES,
})

_PROSODIA: Mapping[PresenceMode, Prosodia] = MappingProxyType({
    PresenceMode.CALMA: Prosodia.NEUTRA_CALIDA,
    PresenceMode.ALEGRIA_SUAVE: Prosodia.CALIDA,
    PresenceMode.ENTUSIASMO: Prosodia.ANIMADA,
    PresenceMode.TERNURA: Prosodia.SUAVE_LENTA,
    PresenceMode.PREOCUPACION_SERENA: Prosodia.PAUSADA_BAJA,
    PresenceMode.CONCENTRACION: Prosodia.ENFOCADA,
    PresenceMode.JUEGO: Prosodia.LIGERA,
    PresenceMode.RECUPERACION: Prosodia.TRANQUILA_BAJA,
})

_COPY_KEY: Mapping[PresenceMode, PresenceCopyKey] = MappingProxyType({
    PresenceMode.CALMA: PresenceCopyKey.CALMA,
    PresenceMode.ALEGRIA_SUAVE: PresenceCopyKey.ALEGRIA_SUAVE,
    PresenceMode.ENTUSIASMO: PresenceCopyKey.ENTUSIASMO,
    PresenceMode.TERNURA: PresenceCopyKey.TERNURA,
    PresenceMode.PREOCUPACION_SERENA: PresenceCopyKey.PREOCUPACION,
    PresenceMode.CONCENTRACION: PresenceCopyKey.CONCENTRACION,
    PresenceMode.JUEGO: PresenceCopyKey.JUEGO,
    PresenceMode.RECUPERACION: PresenceCopyKey.RECUPERACION,
})


def valencia_de(modo: PresenceMode) -> int:
    return _VALENCIA[modo]


def energia_de(modo: PresenceMode) -> int:
    return _ENERGIA[modo]


def expresion_de(modo: PresenceMode) -> Expresion:
    return _EXPRESION[modo]


def prosodia_de(modo: PresenceMode) -> Prosodia:
    return _PROSODIA[modo]


def copy_key_de(modo: PresenceMode) -> PresenceCopyKey:
    return _COPY_KEY[modo]


def modo_objetivo_de(senal: PresenceSignal) -> PresenceMode | None:
    """Modo al que apunta una señal; None para las señales de calma."""
    return SENAL_A_MODO.get(senal)


# --- Espacio canónico -------------------------------------------------------


def canonicalizar(
    modo: PresenceMode, intensidad: int
) -> tuple[PresenceMode, int]:
    """Colapsa cualquier par al espacio canónico de 22 estados (v1.2 §2.1).

    Pura y TOTAL, pero sin coerción de tipos (auditoría C11.1, defecto 2):
    un modo que no sea `PresenceMode` o una intensidad que no sea un entero
    REAL (`bool`, float, str…) degradan a `calma/0` fail-closed. Los
    enteros reales fuera de [0,3] SÍ se saturan y se re-canonicalizan;
    `calma` solo existe con 0 y un modo no-calma con 0 ES calma/0."""
    if not isinstance(modo, PresenceMode):
        return (PresenceMode.CALMA, 0)
    if isinstance(intensidad, bool) or not isinstance(intensidad, int):
        return (PresenceMode.CALMA, 0)
    intensidad = max(INTENSIDAD_MIN, min(INTENSIDAD_MAX, intensidad))
    if modo is PresenceMode.CALMA or intensidad == 0:
        return (PresenceMode.CALMA, 0)
    return (modo, intensidad)


def estado_inicial(ahora: datetime) -> PresenceState:
    """`calma/0`, el único estado de arranque. Exige instante aware."""
    return PresenceState(
        modo=PresenceMode.CALMA,
        intensidad=0,
        desde=ahora,
        ultimo_impulso=ahora,
        ultima_actividad=ahora,
        origen=PresenceOrigin.INICIAL,
    )


# --- Internos (todos devuelven objetos NUEVOS; nada muta) -------------------


def _es_naive(instante: datetime) -> bool:
    return instante.tzinfo is None


def _es_retroceso(estado: PresenceState, ahora: datetime) -> bool:
    """Reloj hacia atrás (auditoría C11.1, defecto 4): un instante anterior
    a cualquier timestamp conocido no puede incrementar intensidad, mover
    timestamps hacia atrás ni habilitar cambios de modo — la transición es
    la identidad (o calma/0 si está desactivada), sin inventar tiempo."""
    return ahora < max(
        estado.desde, estado.ultimo_impulso, estado.ultima_actividad
    )


def _utc(instante: datetime) -> datetime:
    return instante.astimezone(timezone.utc)


def _fallo_cerrado(estado: PresenceState) -> PresenceState:
    """Entrada inválida ⇒ el estado seguro, sin lanzar (v1.2 §2.3). Conserva
    los timestamps del estado: no inventa instantes."""
    return PresenceState(
        modo=PresenceMode.CALMA,
        intensidad=0,
        desde=estado.desde,
        ultimo_impulso=estado.ultimo_impulso,
        ultima_actividad=estado.ultima_actividad,
        origen=PresenceOrigin.INICIAL,
    )


def _calma(
    estado: PresenceState, ahora: datetime, origen: PresenceOrigin
) -> PresenceState:
    return PresenceState(
        modo=PresenceMode.CALMA,
        intensidad=0,
        desde=ahora,
        ultimo_impulso=ahora,
        ultima_actividad=estado.ultima_actividad,
        origen=origen,
    )


def _tocar(estado: PresenceState, ahora: datetime) -> PresenceState:
    """Solo refresca la actividad (hubo turno aceptado); la parte emocional
    es la identidad."""
    return PresenceState(
        modo=estado.modo,
        intensidad=estado.intensidad,
        desde=estado.desde,
        ultimo_impulso=estado.ultimo_impulso,
        ultima_actividad=ahora,
        origen=estado.origen,
    )


def _apagado(resultado: PresenceState) -> PresenceState:
    """`enabled=False`: el MISMO pipeline ya corrió; su resultado se fuerza
    a calma/0 conservando sus timestamps (v1.2 correcciones 11)."""
    if resultado.modo is PresenceMode.CALMA and resultado.intensidad == 0:
        return resultado
    return PresenceState(
        modo=PresenceMode.CALMA,
        intensidad=0,
        desde=resultado.desde,
        ultimo_impulso=resultado.ultimo_impulso,
        ultima_actividad=resultado.ultima_actividad,
        origen=PresenceOrigin.INICIAL,
    )


# --- Avance perezoso (decaimiento y expiraciones) ---------------------------


def avance_presencia(
    estado: PresenceState, ahora: datetime, *, enabled: bool = True
) -> PresenceState:
    """Una sola expresión de tiempo gobierna «¿cambió?» y «¿a qué?» (patrón
    `avance_calendario`). Orden vinculante de reglas (v1.2 §2.3):
    1) inactividad ≥ 2 h → calma/0; 2) preocupación ≥ 1800 s desde la
    ENTRADA al modo (se refuerce o no) → calma/0; 3) un escalón de
    intensidad por cada 600 s completos desde `ultimo_impulso`, con el
    ancla avanzada en pasos exactos. Un retroceso de reloj produce tiempos
    negativos ⇒ ningún cambio y ningún estado inválido."""
    resultado = _avanzar(estado, ahora)
    if not enabled:
        return _apagado(resultado)
    return resultado


def _avanzar(estado: PresenceState, ahora: datetime) -> PresenceState:
    if _es_naive(ahora):
        return _fallo_cerrado(estado)
    ahora = _utc(ahora)
    if _es_retroceso(estado, ahora):
        return estado

    inactivo_s = (ahora - estado.ultima_actividad).total_seconds()
    if inactivo_s >= INACTIVIDAD_MAX_S:
        return _calma(estado, ahora, PresenceOrigin.EXPIRACION)

    if estado.modo is PresenceMode.CALMA:
        return estado

    if estado.modo is PresenceMode.PREOCUPACION_SERENA:
        en_modo_s = (ahora - estado.desde).total_seconds()
        if en_modo_s >= PREOCUPACION_MAX_S:
            return _calma(estado, ahora, PresenceOrigin.TOPE_DE_MODO)

    transcurrido_s = (ahora - estado.ultimo_impulso).total_seconds()
    if transcurrido_s < DECAIMIENTO_S:
        return estado
    escalones = int(transcurrido_s // DECAIMIENTO_S)
    modo, intensidad = canonicalizar(
        estado.modo, estado.intensidad - escalones
    )
    if (modo, intensidad) == (PresenceMode.CALMA, 0):
        return _calma(estado, ahora, PresenceOrigin.DECAIMIENTO)
    return PresenceState(
        modo=modo,
        intensidad=intensidad,
        desde=estado.desde,
        ultimo_impulso=estado.ultimo_impulso
        + timedelta(seconds=escalones * DECAIMIENTO_S),
        ultima_actividad=estado.ultima_actividad,
        origen=PresenceOrigin.DECAIMIENTO,
    )


# --- Transición por señal (un paso por turno aceptado) ----------------------


def aplicar_senal(
    estado: PresenceState,
    senal: PresenceSignal | None,
    ahora: datetime,
    *,
    enabled: bool = True,
) -> PresenceState:
    """Aplica a lo sumo UN escalón por turno (v1.2 §2.4), SIEMPRE sobre el
    estado ya avanzado al instante recibido: decaimiento, inactividad y
    tope de preocupación no pueden eludirse con una señal (auditoría
    C11.1, defecto 3). `None` = turno aceptado sin señal: también avanza y
    después registra la actividad.
    Las señales de calma (resolución, bajada, reinicio) vuelven a calma/0
    de inmediato saltándose la permanencia. Un cambio de MODO exige
    `PERMANENCIA_MIN_S` en el modo actual; si no se cumple, la señal hacia
    otro modo NO hace nada (jamás refuerza un modo que no es el suyo), salvo
    la calma inicial que acepta su primera señal sin espera. El
    refuerzo del MISMO modo no es cambio de modo y siempre está permitido,
    saturado en 3. Pura y total: fail-closed a calma/0, y al ser el estado
    frozen, ninguna excepción puede dejarlo parcialmente mutado."""
    resultado = _aplicar(estado, senal, ahora)
    if not enabled:
        return _apagado(resultado)
    return resultado


def _aplicar(
    estado: PresenceState, senal: PresenceSignal | None, ahora: datetime
) -> PresenceState:
    if _es_naive(ahora):
        return _fallo_cerrado(estado)
    ahora = _utc(ahora)
    if _es_retroceso(estado, ahora):
        return estado

    # Avance PEREZOSO antes de la señal (auditoría C11.1, defecto 3): el
    # decaimiento, la inactividad y el tope de preocupación no pueden
    # eludirse — una señal del mismo modo sobre un estado vencido no
    # conserva intensidad obsoleta.
    estado = _avanzar(estado, ahora)

    if senal is None:
        return _tocar(estado, ahora)

    origen_calma = _SENALES_DE_CALMA.get(senal)
    if origen_calma is not None:
        if (
            estado.modo is PresenceMode.CALMA
            and estado.intensidad == 0
        ):
            return _tocar(estado, ahora)
        cerrado = _calma(estado, ahora, origen_calma)
        return _tocar(cerrado, ahora)

    objetivo = SENAL_A_MODO[senal]
    origen = (
        PresenceOrigin.ACCION_CONFIRMADA
        if senal is PresenceSignal.ACCION_CONFIRMADA
        else PresenceOrigin.SENAL_DE_MAX
    )

    if objetivo is estado.modo:
        modo, intensidad = canonicalizar(
            estado.modo, min(INTENSIDAD_MAX, estado.intensidad + 1)
        )
        return PresenceState(
            modo=modo,
            intensidad=intensidad,
            desde=estado.desde,
            ultimo_impulso=ahora,
            ultima_actividad=ahora,
            origen=origen,
        )

    en_modo_s = (ahora - estado.desde).total_seconds()
    # La calma inicial no tiene un tono anterior que estabilizar: la primera
    # señal válida sí se refleja desde el primer turno. No altera resolución,
    # expiración, desactivación ni la protección ante relojes hacia atrás.
    inicial = estado.modo is PresenceMode.CALMA and estado.origen is PresenceOrigin.INICIAL
    if not inicial and en_modo_s < PERMANENCIA_MIN_S:
        return _tocar(estado, ahora)

    return PresenceState(
        modo=objetivo,
        intensidad=1,
        desde=ahora,
        ultimo_impulso=ahora,
        ultima_actividad=ahora,
        origen=origen,
    )
