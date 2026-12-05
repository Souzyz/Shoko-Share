"""Aritmética PURA del selector de fechas de Recordatorios (selector II).

Sin Qt y sin reloj propio: todo entra por parámetro; este módulo nunca
consulta la fecha del sistema. El «hoy» llega del `ReminderEditorContextDTO`
que produce la fachada
(diseño vinculante `ASUNA_selector_fecha_hora_v1.1.md` §3.7 y A5-A7), de modo
que la vista jamás consulta el reloj del sistema ni la configuración.

Aquí vive lo que se puede probar sin pintar nada: rejilla mensual, navegación
entre meses/años, accesos rápidos y nombres accesibles en español.
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import date, timedelta

MESES = (
    "enero", "febrero", "marzo", "abril", "mayo", "junio",
    "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre",
)
DIAS_SEMANA = ("L", "M", "X", "J", "V", "S", "D")
DIAS_SEMANA_COMPLETOS = (
    "lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo",
)
# Plural para el resumen vivo: «los lunes y jueves» (los cinco primeros son
# invariables en español; solo sábado y domingo cambian).
DIAS_SEMANA_PLURAL = (
    "lunes", "martes", "miércoles", "jueves", "viernes", "sábados", "domingos",
)
FILAS_REJILLA = 6
COLUMNAS_REJILLA = 7

SABADO = 5
DOMINGO = 6


@dataclass(frozen=True)
class DiaRejilla:
    """Una celda del calendario. `del_mes` distingue los días de relleno."""

    fecha: date
    del_mes: bool
    es_hoy: bool
    pasado: bool

    @property
    def seleccionable(self) -> bool:
        """Un día pasado no se puede elegir (ayuda visual; el veredicto final
        lo sigue dando el dominio en «Vista previa»)."""
        return not self.pasado

    def nombre_accesible(self) -> str:
        """«jueves 6 de agosto de 2026», más el motivo si no es elegible."""
        dia_semana = DIAS_SEMANA_COMPLETOS[self.fecha.weekday()]
        base = (
            f"{dia_semana} {self.fecha.day} de "
            f"{MESES[self.fecha.month - 1]} de {self.fecha.year}"
        )
        if self.pasado:
            return f"{base}, ya pasó"
        if self.es_hoy:
            return f"{base}, hoy"
        return base


def titulo_mes(ano: int, mes: int) -> str:
    """«agosto 2026», en español y bajo nuestro control (no depende del
    locale del sistema)."""
    return f"{MESES[mes - 1]} {ano}"


def mes_siguiente(ano: int, mes: int) -> tuple[int, int]:
    return (ano + 1, 1) if mes == 12 else (ano, mes + 1)


def mes_anterior(ano: int, mes: int) -> tuple[int, int]:
    return (ano - 1, 12) if mes == 1 else (ano, mes - 1)


def dias_del_mes(ano: int, mes: int) -> int:
    """Días reales del mes (28/29 en febrero según año bisiesto)."""
    return calendar.monthrange(ano, mes)[1]


def rejilla_mensual(
    ano: int, mes: int, *, hoy: date | None, seleccion: date | None = None
) -> tuple[DiaRejilla, ...]:
    """Rejilla de 6×7 empezando en lunes, con relleno de los meses vecinos.

    `hoy` SIEMPRE se inyecta (viene del contexto de la fachada). Un día es
    `pasado` si es estrictamente anterior a `hoy`.

    Sin `hoy` —contexto vencido y refresco fallido, §A7— NADA se marca como hoy
    ni como pasado: las ayudas se vuelven neutras en vez de suponer una fecha.
    El veredicto real lo sigue dando el dominio en «Vista previa».
    """
    primero = date(ano, mes, 1)
    desplazamiento = primero.weekday()  # lunes = 0
    inicio = primero - timedelta(days=desplazamiento)
    celdas: list[DiaRejilla] = []
    for indice in range(FILAS_REJILLA * COLUMNAS_REJILLA):
        actual = inicio + timedelta(days=indice)
        celdas.append(
            DiaRejilla(
                fecha=actual,
                del_mes=(actual.month == mes and actual.year == ano),
                es_hoy=(hoy is not None and actual == hoy),
                pasado=(hoy is not None and actual < hoy),
            )
        )
    return tuple(celdas)


def mover_foco(actual: date, tecla: str) -> date:
    """Navegación por teclado dentro de la rejilla. PURA: devuelve la fecha
    a la que se movería el foco. Las teclas son nombres estables, no códigos
    de Qt, para que la lógica sea probable sin ventana."""
    if tecla == "izquierda":
        return actual - timedelta(days=1)
    if tecla == "derecha":
        return actual + timedelta(days=1)
    if tecla == "arriba":
        return actual - timedelta(days=7)
    if tecla == "abajo":
        return actual + timedelta(days=7)
    if tecla == "inicio":
        return actual.replace(day=1)
    if tecla == "fin":
        return actual.replace(day=dias_del_mes(actual.year, actual.month))
    if tecla == "mes_anterior":
        ano, mes = mes_anterior(actual.year, actual.month)
        return date(ano, mes, min(actual.day, dias_del_mes(ano, mes)))
    if tecla == "mes_siguiente":
        ano, mes = mes_siguiente(actual.year, actual.month)
        return date(ano, mes, min(actual.day, dias_del_mes(ano, mes)))
    return actual


# ---------------------------------------------------------------------------
# Accesos rápidos (solo aplican al modo «Una vez»)
# ---------------------------------------------------------------------------


def acceso_hoy(hoy: date) -> date:
    return hoy


def acceso_manana(hoy: date) -> date:
    return hoy + timedelta(days=1)


def acceso_fin_de_semana(hoy: date) -> date:
    """Sábado, con la regla acordada: si hoy YA es sábado o domingo, se usa el
    día futuro más próximo dentro del fin de semana en curso mientras todavía
    sea posible; solo después se pasa al sábado siguiente.

    - sábado  → el propio sábado (hoy)
    - domingo → el propio domingo (hoy); el sábado de ese fin de semana ya pasó
    - resto   → el próximo sábado
    """
    dia = hoy.weekday()
    if dia == SABADO or dia == DOMINGO:
        return hoy
    return hoy + timedelta(days=(SABADO - dia))


def acceso_en_una_semana(hoy: date) -> date:
    return hoy + timedelta(days=7)


ACCESOS_RAPIDOS = (
    ("hoy", "Hoy", acceso_hoy),
    ("manana", "Mañana", acceso_manana),
    ("fin_de_semana", "Este fin de semana", acceso_fin_de_semana),
    ("una_semana", "En una semana", acceso_en_una_semana),
)


def fecha_humana(valor: date) -> str:
    """«jueves 6 de agosto» — sin año cuando no aporta, en español propio."""
    return (
        f"{DIAS_SEMANA_COMPLETOS[valor.weekday()]} {valor.day} de "
        f"{MESES[valor.month - 1]}"
    )


def fecha_relativa(valor: date, hoy: date | None) -> str:
    """«hoy», «mañana» o «el jueves 6 de agosto».

    Sin `hoy` NUNCA afirma proximidad (§A7): devuelve la fecha completa, que es
    cierta sin necesidad de saber en qué día estamos.
    """
    if hoy is not None:
        if valor == hoy:
            return "hoy"
        if valor == hoy + timedelta(days=1):
            return "mañana"
    return f"el {fecha_humana(valor)}"


def dias_humanos(dias: tuple[int, ...]) -> str:
    """«los lunes y jueves» — en orden de la semana, sin repetir."""
    nombres = [DIAS_SEMANA_PLURAL[d] for d in sorted(set(dias))]
    if not nombres:
        return ""
    if len(nombres) == 1:
        return f"los {nombres[0]}"
    return f"los {', '.join(nombres[:-1])} y {nombres[-1]}"
