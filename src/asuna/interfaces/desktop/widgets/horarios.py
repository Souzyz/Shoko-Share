"""Aritmética PURA del selector de hora, día del mes e intervalo (selector III).

Sin Qt y sin reloj propio: todo entra por parámetro; este módulo nunca consulta
la hora del sistema. Acompaña a `widgets/fechas.py`, que resuelve el calendario.

Invariante central del diseño vinculante
(`ASUNA_selector_fecha_hora_v1.1.md` §3.5 y A8): **un valor existente jamás se
redondea ni se desplaza**. Una hora fuera de la cuadrícula de cuartos aparece
como valor propio intercalado entre los cuartos vecinos —07:15 · 07:30 ·
[07:37] · 07:45 · 08:00—, no como una cuadrícula corrida a 07:22/07:37/07:52; y
un intervalo de 37 minutos convive con los valores frecuentes sin sustituirlos.
Mientras el usuario no toque un control, el borrador conserva el valor original tal
cual llegó, incluidos segundos si los tuviera.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import time

# --- Hora -------------------------------------------------------------------

PASO_MINUTOS = 15          # pasos principales de la rueda
AJUSTE_FINO = 5            # ±5 min con botones visibles (y Shift+flecha)
CUARTOS_A_CADA_LADO = 2    # ventana de la rueda alrededor del valor
MINUTOS_DEL_DIA = 24 * 60
ULTIMO_MINUTO = MINUTOS_DEL_DIA - 1     # 23:59
CUARTOS_TOTALES = MINUTOS_DEL_DIA // PASO_MINUTOS

# Franjas del día en español de México. La frontera de «noche» está en las
# 19:00 porque el diseño escribe «7:30 de la noche» (§3.4): el resumen debe
# leerse como lo diríal usuario, sin am/pm ambiguo.
FRANJA_MADRUGADA = "madrugada"
FRANJA_MANANA = "mañana"
FRANJA_TARDE = "tarde"
FRANJA_NOCHE = "noche"

# Chips de franja: etiqueta visible y hora que rellenan (§3.4).
FRANJAS = (
    ("manana", "Mañana", time(9, 0)),
    ("tarde", "Tarde", time(15, 0)),
    ("noche", "Noche", time(20, 0)),
)


def minutos_de(valor: time) -> int:
    """Minutos desde medianoche (trunca segundos: sirve para ordenar, nunca
    para sustituir el valor original)."""
    return valor.hour * 60 + valor.minute


def hora_de(minutos: int) -> time:
    """Hora exacta a partir de minutos desde medianoche."""
    return time(minutos // 60, minutos % 60)


def es_cuarto(valor: time) -> bool:
    """¿El valor cae EXACTAMENTE en un paso principal de la rueda?"""
    return (
        valor.second == 0
        and valor.microsecond == 0
        and minutos_de(valor) % PASO_MINUTOS == 0
    )


def franja_de(valor: time) -> str:
    if valor.hour < 6:
        return FRANJA_MADRUGADA
    if valor.hour < 12:
        return FRANJA_MANANA
    if valor.hour < 19:
        return FRANJA_TARDE
    return FRANJA_NOCHE


def hora_corta(valor: time) -> str:
    """«07:37» — etiqueta compacta de la rueda, sin ambigüedad de 12/24 h."""
    return f"{valor.hour:02d}:{valor.minute:02d}"


def hora_humana(valor: time) -> str:
    """«7:37 de la mañana» — como lo diríal usuario, sin am/pm."""
    doce = valor.hour % 12 or 12
    return f"{doce}:{valor.minute:02d} de la {franja_de(valor)}"


@dataclass(frozen=True)
class OpcionHora:
    """Una posición de la rueda. `propia` marca el valor exacto que no cae en
    un cuarto: existe POR el valor guardado, no por la cuadrícula."""

    valor: time
    actual: bool
    propia: bool

    def etiqueta(self) -> str:
        return hora_corta(self.valor)

    def nombre_accesible(self) -> str:
        base = hora_humana(self.valor)
        return f"{base}, hora actual" if self.actual else base


def _clave(valor: time) -> int:
    """Orden estable de la rueda al segundo (para intercalar un valor propio
    con segundos junto a su cuarto)."""
    return valor.hour * 3600 + valor.minute * 60 + valor.second


def rueda_horas(
    actual: time | None, *, a_cada_lado: int = CUARTOS_A_CADA_LADO
) -> tuple[OpcionHora, ...]:
    """Cuartos alrededor de `actual`, con el valor exacto INTERCALADO si no cae
    en un cuarto (A8). Sin `actual` la rueda está vacía: sin hora elegida no se
    inventa un «ahora» —eso lo decidel usuario con un chip de franja—.

    La ventana conserva siempre el mismo número de cuartos (se desplaza al
    tocar los bordes del día) para que la fila no cambie de tamaño.
    """
    if actual is None:
        return ()
    visibles = 2 * a_cada_lado + 1
    piso = minutos_de(actual) // PASO_MINUTOS
    primero = max(0, min(piso - a_cada_lado, CUARTOS_TOTALES - visibles))
    cuartos = [
        hora_de((primero + i) * PASO_MINUTOS) for i in range(visibles)
    ]
    exacto = es_cuarto(actual)
    opciones = [
        OpcionHora(valor=c, actual=(exacto and c == actual), propia=False)
        for c in cuartos
    ]
    if not exacto:
        opciones.append(OpcionHora(valor=actual, actual=True, propia=True))
        opciones.sort(key=lambda o: _clave(o.valor))
    return tuple(opciones)


def cuarto_anterior(actual: time) -> time:
    """Paso principal previo. Desde un valor intermedio baja al cuarto de
    abajo (07:37 → 07:30): es una acción EXPLÍCITA del usuario, no un redondeo."""
    minutos = minutos_de(actual)
    if es_cuarto(actual):
        return hora_de(max(0, minutos - PASO_MINUTOS))
    return hora_de(minutos - minutos % PASO_MINUTOS)


def cuarto_siguiente(actual: time) -> time:
    minutos = minutos_de(actual)
    siguiente = minutos - minutos % PASO_MINUTOS + PASO_MINUTOS
    return hora_de(min(siguiente, CUARTOS_TOTALES * PASO_MINUTOS - PASO_MINUTOS))


def ajustar_hora(actual: time, delta: int) -> time:
    """Ajuste fino en minutos. NO envuelve al día siguiente: el día lo decide
    el calendario, no la rueda; en los extremos se queda quieta."""
    minutos = max(0, min(minutos_de(actual) + delta, ULTIMO_MINUTO))
    return hora_de(minutos)


# --- Día del mes ------------------------------------------------------------

DIA_MES_MINIMO = 1
DIA_MES_MAXIMO = 31
DIAS_AJUSTABLES = (29, 30, 31)
VISIBLES_DIA_MES = 7   # valores a la vista en la rueda horizontal
# A3/A4: lenguaje condicional («quedaría»), nunca de ejecución, y solo cuando
# hay un día ajustable seleccionado.
AVISO_DIA_AJUSTABLE = "En los meses más cortos, quedaría para el último día."


@dataclass(frozen=True)
class OpcionDiaMes:
    numero: int
    actual: bool

    @property
    def ajustable(self) -> bool:
        """29, 30 y 31 pueden caer fuera de un mes corto (A2)."""
        return self.numero in DIAS_AJUSTABLES

    def etiqueta(self) -> str:
        return str(self.numero)

    def nombre_accesible(self) -> str:
        base = f"día {self.numero}"
        if self.ajustable:
            return f"{base}, puede ajustarse en meses más cortos"
        return base


def opciones_dia_mes(actual: int | None) -> tuple[OpcionDiaMes, ...]:
    """Los 31 días completos (A1): 29-31 siguen siendo elegibles."""
    return tuple(
        OpcionDiaMes(numero=n, actual=(n == actual))
        for n in range(DIA_MES_MINIMO, DIA_MES_MAXIMO + 1)
    )


def ventana_dias_mes(
    actual: int | None, *, visibles: int = VISIBLES_DIA_MES
) -> tuple[OpcionDiaMes, ...]:
    """Los valores A LA VISTA de la rueda horizontal, centrados en el actual.

    Los 31 días siguen estando disponibles: la ventana se desplaza con la
    navegación en vez de mostrarlos todos a la vez, que llenaba media pantalla.
    En los extremos la ventana se corre para conservar el mismo número de
    valores y que la fila no cambie de ancho.
    """
    visibles = max(1, min(visibles, DIA_MES_MAXIMO))
    if actual is None:
        inicio = DIA_MES_MINIMO
    else:
        inicio = min(
            max(DIA_MES_MINIMO, actual - visibles // 2),
            DIA_MES_MAXIMO - visibles + 1,
        )
    return tuple(
        OpcionDiaMes(numero=n, actual=(n == actual))
        for n in range(inicio, inicio + visibles)
    )


def dia_mes_anterior(actual: int) -> int:
    return max(DIA_MES_MINIMO, actual - 1)


def dia_mes_siguiente(actual: int) -> int:
    return min(DIA_MES_MAXIMO, actual + 1)


def aviso_dia_mes(actual: int | None) -> str | None:
    """El aviso aparece SOLO con 29, 30 o 31 seleccionado (A3)."""
    if actual in DIAS_AJUSTABLES:
        return AVISO_DIA_AJUSTABLE
    return None


def dia_mes_humano(dia: int) -> str:
    return f"el día {dia} de cada mes"


# --- Intervalo --------------------------------------------------------------

INTERVALO_MINIMO = 1
INTERVALO_MAXIMO = 100000  # mismo rango que el formulario sellado
INTERVALOS_FRECUENTES = (15, 30, 45, 60, 90, 120)


@dataclass(frozen=True)
class OpcionIntervalo:
    minutos: int
    actual: bool
    propia: bool

    def etiqueta(self) -> str:
        return str(self.minutos)

    def nombre_accesible(self) -> str:
        base = intervalo_humano(self.minutos)
        return f"{base}, intervalo actual" if self.actual else base


def intervalo_humano(minutos: int) -> str:
    """«90 minutos» — exacto, sin convertir a horas ni redondear."""
    return "1 minuto" if minutos == 1 else f"{minutos} minutos"


def opciones_intervalo(actual: int | None) -> tuple[OpcionIntervalo, ...]:
    """Valores frecuentes con el intervalo existente INTERCALADO si no es uno
    de ellos (§3.5): 37 minutos convive con 30 y 45, no los sustituye."""
    valores = list(INTERVALOS_FRECUENTES)
    propio = actual is not None and actual not in INTERVALOS_FRECUENTES
    if propio:
        valores.append(actual)
        valores.sort()
    return tuple(
        OpcionIntervalo(
            minutos=v, actual=(v == actual), propia=(propio and v == actual)
        )
        for v in valores
    )


def ajustar_intervalo(actual: int, delta: int) -> int:
    """Ajuste fino del intervalo, acotado al rango del formulario."""
    return max(INTERVALO_MINIMO, min(actual + delta, INTERVALO_MAXIMO))
