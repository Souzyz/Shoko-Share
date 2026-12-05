"""Pruebas del `get_reminder_draft` REAL de la fachada (C10.7, MC-B).

El smoke de la matriz atrapó un `NameError`: `facade.py` usaba
`ReminderRecurrenceKind` sin importarlo, así que abrir la edición de un
recordatorio fallaba en la app real. Ninguna prueba llamaba a este método de
la fachada (solo existía un doble en el controlador), por eso la suite no lo
veía. Aquí se ejercita la fachada REAL, cubriendo cada clase de recurrencia.
"""

from __future__ import annotations

from datetime import date, time

import pytest

from asuna.core.reminders.models import RecurrenceKind
from asuna.core.reminders.service import ReminderEditableView
from asuna.interfaces.presentation.dtos import (
    ReminderRecurrenceKind,
    StructuredReminderDraft,
)
from asuna.interfaces.presentation.facade import PresentationFacade
from asuna.interfaces.presentation.refs import ReminderRef

CONTENIDO = "contenido de prueba, jamás real"


class _ReminderServiceFalso:
    """Doble del SERVICIO de dominio (no de la fachada): devuelve una vista
    editable ya descifrada, como haría el núcleo tras `get_editable`."""

    def __init__(self, editable: ReminderEditableView | None) -> None:
        self._editable = editable
        self.pedidos: list[str] = []

    async def get_editable(self, reminder_id: str) -> ReminderEditableView | None:
        self.pedidos.append(reminder_id)
        return self._editable


def _fachada(editable: ReminderEditableView | None) -> PresentationFacade:
    """Fachada REAL con el servicio de recordatorios sustituido."""
    facade = PresentationFacade.__new__(PresentationFacade)
    facade._closing = False
    facade._reminder = _ReminderServiceFalso(editable)
    return facade


def _ref() -> ReminderRef:
    return ReminderRef(
        reminder_id="rec-1", row_version=3, expected_status="active"
    )


class TestGetReminderDraftReal:
    async def test_once_devuelve_dto_sin_nameerror(self) -> None:
        editable = ReminderEditableView(
            content=CONTENIDO,
            kind=RecurrenceKind.ONCE,
            date_local=date(2026, 8, 1),
            time_local=time(9, 30),
        )
        draft = await _fachada(editable).get_reminder_draft(_ref())
        assert isinstance(draft, StructuredReminderDraft)
        assert draft.recurrencia is ReminderRecurrenceKind.ONCE
        assert draft.contenido == CONTENIDO
        assert draft.fecha == date(2026, 8, 1)
        assert draft.hora == time(9, 30)
        assert draft.intervalo_min is None

    async def test_daily(self) -> None:
        editable = ReminderEditableView(
            content=CONTENIDO, kind=RecurrenceKind.DAILY, time_local=time(7, 0)
        )
        draft = await _fachada(editable).get_reminder_draft(_ref())
        assert draft.recurrencia is ReminderRecurrenceKind.DAILY
        assert draft.hora == time(7, 0)
        assert draft.fecha is None

    async def test_weekly_conserva_dias(self) -> None:
        editable = ReminderEditableView(
            content=CONTENIDO,
            kind=RecurrenceKind.WEEKLY,
            time_local=time(20, 15),
            days_of_week=(0, 2, 4),
        )
        draft = await _fachada(editable).get_reminder_draft(_ref())
        assert draft.recurrencia is ReminderRecurrenceKind.WEEKLY
        assert draft.dias_semana == (0, 2, 4)

    async def test_monthly_conserva_dia_del_mes(self) -> None:
        editable = ReminderEditableView(
            content=CONTENIDO,
            kind=RecurrenceKind.MONTHLY,
            time_local=time(12, 0),
            day_of_month=15,
        )
        draft = await _fachada(editable).get_reminder_draft(_ref())
        assert draft.recurrencia is ReminderRecurrenceKind.MONTHLY
        assert draft.dia_mes == 15

    async def test_interval_convierte_segundos_a_minutos(self) -> None:
        editable = ReminderEditableView(
            content=CONTENIDO,
            kind=RecurrenceKind.INTERVAL,
            interval_seconds=90 * 60,
        )
        draft = await _fachada(editable).get_reminder_draft(_ref())
        assert draft.recurrencia is ReminderRecurrenceKind.INTERVAL
        assert draft.intervalo_min == 90

    async def test_todas_las_recurrencias_del_dominio_estan_cubiertas(self) -> None:
        # Si el dominio gana una recurrencia nueva, esta prueba obliga a
        # cubrirla aquí (y a comprobar que la fachada la traduce).
        cubiertas = {
            RecurrenceKind.ONCE,
            RecurrenceKind.DAILY,
            RecurrenceKind.WEEKLY,
            RecurrenceKind.MONTHLY,
            RecurrenceKind.INTERVAL,
        }
        assert set(RecurrenceKind) == cubiertas
        for kind in RecurrenceKind:
            editable = ReminderEditableView(content=CONTENIDO, kind=kind)
            draft = await _fachada(editable).get_reminder_draft(_ref())
            assert draft is not None
            assert draft.recurrencia.value == kind.value

    async def test_recordatorio_inexistente_devuelve_none(self) -> None:
        assert await _fachada(None).get_reminder_draft(_ref()) is None

    async def test_durante_el_cierre_no_consulta(self) -> None:
        facade = _fachada(
            ReminderEditableView(content=CONTENIDO, kind=RecurrenceKind.DAILY)
        )
        facade._closing = True
        assert await facade.get_reminder_draft(_ref()) is None
        assert facade._reminder.pedidos == []  # ni siquiera pregunta

    async def test_sin_capacidad_de_recordatorios_devuelve_none(self) -> None:
        facade = PresentationFacade.__new__(PresentationFacade)
        facade._closing = False
        facade._reminder = None
        assert await facade.get_reminder_draft(_ref()) is None

    async def test_el_repr_del_draft_no_expone_contenido(self) -> None:
        # Privacidad: el borrador viaja a la vista, pero su repr no filtra.
        editable = ReminderEditableView(
            content=CONTENIDO, kind=RecurrenceKind.DAILY, time_local=time(8, 0)
        )
        draft = await _fachada(editable).get_reminder_draft(_ref())
        assert CONTENIDO not in repr(draft)
        assert CONTENIDO not in str(draft)
        assert draft.contenido == CONTENIDO  # sí lo entrega explícito


class TestImportsDeLaFachada:
    def test_los_nombres_usados_estan_importados(self) -> None:
        # Guarda de regresión: todo nombre de dtos que la fachada usa en
        # RUNTIME debe existir en su espacio de módulo (el NameError vivía
        # justo aquí, invisible para el tipado).
        import asuna.interfaces.presentation.facade as facade_mod

        for nombre in (
            "ReminderRecurrenceKind",
            "StructuredReminderDraft",
            "ReminderQuestionKind",
            "ReminderCardDTO",
        ):
            assert hasattr(facade_mod, nombre), f"falta el import de {nombre}"
