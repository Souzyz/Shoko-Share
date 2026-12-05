"""Resumen vivo del borrador de un recordatorio (selector IV). PURO.

Sin Qt y sin reloj propio. Regla vinculante (§3.6): antes de confirmar, el
editor **nunca** afirma que algo quedó agendado. Se dice «Quedaría para…» y
«Se repetiría…»; el lenguaje de ejecución («te aviso») solo aparece después de
una confirmación exitosa respaldada por el núcleo, y esa copia vive en la
tarjeta de confirmación, no aquí.

Cuando falta un dato, el resumen lo pide con calma en vez de inventarlo; y sin
«hoy» conocido (contexto vencido con refresco fallido, §A7) no afirma
proximidad: dice la fecha completa, que es cierta de todas formas.
"""

from __future__ import annotations

from datetime import date, time

from asuna.interfaces.desktop.widgets.fechas import dias_humanos, fecha_relativa
from asuna.interfaces.desktop.widgets.horarios import (
    dia_mes_humano,
    hora_humana,
    intervalo_humano,
)

FALTA_FECHA_Y_HORA = "Elige una fecha y una hora."
FALTA_FECHA = "Falta la fecha."
FALTA_HORA = "Falta la hora."
FALTA_DIAS = "Elige al menos un día de la semana."
FALTA_DIA_MES = "Elige el día del mes."
FALTA_INTERVALO = "Elige cada cuánto."


def resumen_borrador(
    recurrencia: str,
    *,
    fecha: date | None = None,
    hora: time | None = None,
    dias_semana: tuple[int, ...] = (),
    dia_mes: int | None = None,
    intervalo_min: int | None = None,
    hoy: date | None = None,
) -> str:
    """Una sola frase honesta sobre CUÁNDO. Nunca incluye el contenido."""
    if recurrencia == "once":
        if fecha is None and hora is None:
            return FALTA_FECHA_Y_HORA
        if fecha is None:
            return FALTA_FECHA
        if hora is None:
            return FALTA_HORA
        return (
            f"Quedaría para {fecha_relativa(fecha, hoy)} "
            f"a las {hora_humana(hora)}."
        )
    if recurrencia == "daily":
        if hora is None:
            return FALTA_HORA
        return f"Se repetiría todos los días a las {hora_humana(hora)}."
    if recurrencia == "weekly":
        if not dias_semana:
            return FALTA_DIAS
        if hora is None:
            return FALTA_HORA
        return (
            f"Se repetiría {dias_humanos(dias_semana)} "
            f"a las {hora_humana(hora)}."
        )
    if recurrencia == "monthly":
        if dia_mes is None:
            return FALTA_DIA_MES
        if hora is None:
            return FALTA_HORA
        return (
            f"Se repetiría {dia_mes_humano(dia_mes)} "
            f"a las {hora_humana(hora)}."
        )
    if intervalo_min is None:
        return FALTA_INTERVALO
    return f"Se repetiría cada {intervalo_humano(intervalo_min)}."
