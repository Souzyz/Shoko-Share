"""Fechas en español para lo que lee el modelo."""

from __future__ import annotations

from datetime import date

_WEEKDAYS = ("lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo")
_MONTHS = ("enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto",
           "septiembre", "octubre", "noviembre", "diciembre")


def in_words(day: date) -> str:
    """«viernes 8 de enero». También acepta un `datetime`."""
    return f"{_WEEKDAYS[day.weekday()]} {day.day} de {_MONTHS[day.month - 1]}"
