"""Contexto temporal del editor de recordatorios (selector, commit I).

Diseño vinculante `ASUNA_selector_fecha_hora_v1.1.md` §3.7 y addendum A5-A7:
el contexto viaja SEPARADO del borrador, sale de la MISMA fuente de reloj y
zona horaria que el resto de la fachada, declara su vigencia con
`vigente_hasta`, se refresca en una tarea rastreada mientras el editor está
visible, se cancela al ocultar/cancelar/cerrar, resiste respuestas tardías y
degrada a neutro (sin inventar un «ahora») si el refresco falla.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from asuna.interfaces.desktop.controllers.reminders import (
    RemindersController,
    RemindersState,
)
from asuna.interfaces.presentation.dtos import ReminderEditorContextDTO
from asuna.interfaces.presentation.facade import (
    VIGENCIA_CONTEXTO_EDITOR,
    PresentationFacade,
)
from asuna.interfaces.presentation.refs import ReminderRef

ZONA = "America/Mexico_City"


# ---------------------------------------------------------------------------
# DTO: contrato operativo de vigencia (A5)
# ---------------------------------------------------------------------------


def _contexto(
    *, ahora: datetime | None = None, vigencia_s: float = 60.0
) -> ReminderEditorContextDTO:
    momento = ahora or datetime(2026, 8, 6, 19, 30, tzinfo=ZoneInfo(ZONA))
    return ReminderEditorContextDTO(
        zona_horaria=ZONA,
        ahora_local=momento,
        generado_en=momento,
        vigente_hasta=momento + timedelta(seconds=vigencia_s),
    )


class TestContratoDeVigencia:
    def test_segundos_de_vigencia_es_una_duracion(self) -> None:
        assert _contexto(vigencia_s=60).segundos_de_vigencia() == 60.0
        assert _contexto(vigencia_s=0.5).segundos_de_vigencia() == 0.5

    def test_vigencia_nunca_negativa(self) -> None:
        momento = datetime(2026, 8, 6, 19, 30, tzinfo=ZoneInfo(ZONA))
        vencido = ReminderEditorContextDTO(
            zona_horaria=ZONA,
            ahora_local=momento,
            generado_en=momento,
            vigente_hasta=momento - timedelta(seconds=30),  # ya venció
        )
        assert vencido.segundos_de_vigencia() == 0.0

    def test_vigente_en_es_puro(self) -> None:
        ctx = _contexto(vigencia_s=60)
        assert ctx.vigente_en(ctx.generado_en) is True
        assert ctx.vigente_en(ctx.vigente_hasta) is False  # frontera exclusiva
        assert ctx.vigente_en(ctx.vigente_hasta + timedelta(seconds=1)) is False

    def test_es_inmutable_y_separado_del_borrador(self) -> None:
        from asuna.interfaces.presentation.dtos import StructuredReminderDraft

        ctx = _contexto()
        with pytest.raises(Exception):
            ctx.zona_horaria = "otra"  # type: ignore[misc]
        # El borrador que viaja al núcleo NO transporta zona horaria.
        assert "zona_horaria" not in StructuredReminderDraft.model_fields


# ---------------------------------------------------------------------------
# Fachada: misma fuente de reloj y zona que el resto de la presentación
# ---------------------------------------------------------------------------


class TestFachadaProduceElContexto:
    def _fachada(self, reloj) -> PresentationFacade:  # noqa: ANN001
        facade = PresentationFacade.__new__(PresentationFacade)
        facade._zone = ZoneInfo(ZONA)
        facade._clock = reloj
        return facade

    def test_usa_el_reloj_inyectado_y_la_zona_de_settings(self) -> None:
        instante = datetime(2026, 8, 6, 2, 30, tzinfo=timezone.utc)
        ctx = self._fachada(lambda: instante).get_reminder_editor_context()
        assert ctx.zona_horaria == ZONA
        # 02:30 UTC = 20:30 del día anterior en Ciudad de México.
        assert ctx.ahora_local == instante.astimezone(ZoneInfo(ZONA))
        assert ctx.ahora_local.hour == 20
        assert ctx.ahora_local.date().day == 5

    def test_declara_vigencia_explicita(self) -> None:
        instante = datetime(2026, 8, 6, 2, 30, tzinfo=timezone.utc)
        ctx = self._fachada(lambda: instante).get_reminder_editor_context()
        assert ctx.vigente_hasta == ctx.generado_en + VIGENCIA_CONTEXTO_EDITOR
        assert ctx.segundos_de_vigencia() > 0

    def test_no_toca_almacenamiento_ni_es_asincrona(self) -> None:
        import inspect

        assert not inspect.iscoroutinefunction(
            PresentationFacade.get_reminder_editor_context
        )
        fuente = inspect.getsource(
            PresentationFacade.get_reminder_editor_context
        )
        assert "await" not in fuente

    def test_medianoche_cruza_el_dia_con_la_zona_correcta(self) -> None:
        # 05:30 UTC del 7 = 23:30 del 6 en México: el «hoy» local es el 6.
        instante = datetime(2026, 8, 7, 5, 30, tzinfo=timezone.utc)
        ctx = self._fachada(lambda: instante).get_reminder_editor_context()
        assert ctx.ahora_local.date().day == 6
        assert ctx.ahora_local.hour == 23


# ---------------------------------------------------------------------------
# Controlador: refresco rastreado, cancelación y carreras (A6-A7)
# ---------------------------------------------------------------------------


class _VistaFalsa:
    def __init__(self) -> None:
        self.snapshots: list = []

    def render(self, snapshot) -> None:  # noqa: ANN001
        self.snapshots.append(snapshot)

    def purge(self) -> None: ...


class _FachadaFalsa:
    """Fachada mínima para el controlador: entrega contextos programados."""

    def __init__(self, contextos=None, fallo: Exception | None = None) -> None:  # noqa: ANN001
        self._contextos = list(contextos or [])
        self._fallo = fallo
        self.llamadas = 0

    def events(self):  # noqa: ANN201
        return SimpleNamespace(
            subscribe=lambda *a, **k: (lambda: None),
        )

    def get_reminder_editor_context(self):  # noqa: ANN201
        self.llamadas += 1
        if self._fallo is not None:
            raise self._fallo
        if self._contextos:
            return self._contextos.pop(0)
        return _contexto()

    async def get_reminders_board(self):  # noqa: ANN201
        return SimpleNamespace(
            pendientes=(), hoy=(), proximos=(), historial=(),
            historial_total=0,
        )

    async def get_reminders_board_page(self, cursor=None):  # noqa: ANN001, ANN201
        return SimpleNamespace(
            pendientes=(), hoy=(), proximos=(), historial=(),
            historial_total=0, total_activos=0, totales=(0, 0, 0),
            cursor_siguiente=None, referencia_iso="",
        )

    async def get_reminder_draft(self, ref):  # noqa: ANN001, ANN201
        return None


def _controlador(fachada, *, dormir=None):  # noqa: ANN001, ANN202
    vista = _VistaFalsa()
    tareas: list[asyncio.Task] = []

    def spawn(coro):  # noqa: ANN001
        tarea = asyncio.ensure_future(coro)
        tareas.append(tarea)
        return tarea

    async def sin_dormir(_s: float) -> None:
        await asyncio.sleep(0)

    control = RemindersController(
        fachada, vista, spawn, sleep=dormir or sin_dormir
    )
    control._visible = True
    control._state = RemindersState.READY
    return control, vista, tareas


class TestRefrescoDelContexto:
    async def test_abrir_el_editor_pide_contexto_fresco(self) -> None:
        fachada = _FachadaFalsa()
        control, vista, _t = _controlador(fachada)
        control.begin_create()
        await asyncio.sleep(0)
        assert fachada.llamadas >= 1
        assert control._contexto is not None
        assert control._contexto.zona_horaria == ZONA
        assert vista.snapshots[-1].contexto is not None
        assert vista.snapshots[-1].zona_horaria == ZONA
        control._detener_contexto()

    async def test_la_tarea_esta_rastreada(self) -> None:
        fachada = _FachadaFalsa()
        control, _v, _t = _controlador(fachada)
        control.begin_create()
        await asyncio.sleep(0)
        assert control._ctx_task is not None
        assert control._ctx_task in control._tasks
        control._detener_contexto()

    async def test_al_vencer_solicita_uno_nuevo(self) -> None:
        # Sleep CONTROLADO: cada vencimiento se libera a mano, así el número
        # de vueltas es exacto y la prueba no depende del planificador.
        primero = _contexto(vigencia_s=30)
        segundo = _contexto(
            ahora=datetime(2026, 8, 6, 19, 31, tzinfo=ZoneInfo(ZONA)),
            vigencia_s=30,
        )
        fachada = _FachadaFalsa([primero, segundo])
        esperas: list[float] = []
        vencer = asyncio.Event()

        async def dormir(segundos: float) -> None:
            esperas.append(segundos)
            await vencer.wait()
            vencer.clear()

        control, _v, _t = _controlador(fachada, dormir=dormir)
        control.begin_create()
        await asyncio.sleep(0)
        assert fachada.llamadas == 1
        assert control._contexto.ahora_local.minute == 30
        assert esperas == [30.0], "no agendó con la DURACIÓN de la vigencia"

        vencer.set()                      # vence la vigencia
        for _ in range(4):
            await asyncio.sleep(0)
        assert fachada.llamadas == 2, "no pidió contexto nuevo al vencer"
        assert control._contexto.ahora_local.minute == 31
        control._detener_contexto()

    async def test_ocultar_cancela_y_purga(self) -> None:
        fachada = _FachadaFalsa()
        control, _v, _t = _controlador(fachada)
        control.begin_create()
        await asyncio.sleep(0)
        tarea = control._ctx_task
        control.on_hidden()
        await asyncio.sleep(0)
        assert control._contexto is None
        assert tarea is None or tarea.cancelled() or tarea.done()
        # La zona horaria CONOCIDA se conserva (dato estable).
        assert control._zona_horaria == ZONA

    async def test_cancelar_el_editor_detiene_el_refresco(self) -> None:
        fachada = _FachadaFalsa()
        control, _v, _t = _controlador(fachada)
        control.begin_create()
        await asyncio.sleep(0)
        llamadas = fachada.llamadas
        control.cancel_editor()
        await asyncio.sleep(0)
        assert control._contexto is None
        await asyncio.sleep(0)
        assert fachada.llamadas == llamadas  # no siguió refrescando

    async def test_cerrar_detiene_el_refresco(self) -> None:
        fachada = _FachadaFalsa()
        control, _v, _t = _controlador(fachada)
        control.begin_create()
        await asyncio.sleep(0)
        await control.aclose()
        assert control._contexto is None
        assert [t for t in control._tasks if not t.done()] == []

    async def test_respuesta_tardia_no_reabre_el_editor(self) -> None:
        # El contexto llega DESPUÉS de ocultar: se descarta en silencio.
        entregado = asyncio.Event()
        soltar = asyncio.Event()

        class FachadaLenta(_FachadaFalsa):
            def get_reminder_editor_context(self):  # noqa: ANN201
                self.llamadas += 1
                entregado.set()
                return _contexto()

        fachada = FachadaLenta()

        async def dormir_hasta_soltar(_s: float) -> None:
            await soltar.wait()

        control, vista, _t = _controlador(fachada, dormir=dormir_hasta_soltar)
        control.begin_create()
        await entregado.wait()
        await asyncio.sleep(0)
        control.on_hidden()          # oculta mientras el refresco duerme
        soltar.set()                 # el ciclo despierta TARDE
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert control._contexto is None
        assert control._visible is False
        assert control._state is RemindersState.READY  # no reabrió el editor

    async def test_refresco_fallido_degrada_a_neutro(self) -> None:
        fachada = _FachadaFalsa(fallo=RuntimeError("sin reloj"))
        control, vista, _t = _controlador(fachada)
        control._zona_horaria = ZONA  # zona ya conocida de antes
        control.begin_create()
        await asyncio.sleep(0)
        assert control._contexto is None          # ayudas neutras
        assert control._zona_horaria == ZONA      # zona conservada
        assert vista.snapshots[-1].contexto is None
        assert vista.snapshots[-1].zona_horaria == ZONA

    async def test_el_fallo_no_expone_detalles(self, caplog) -> None:
        import logging

        fachada = _FachadaFalsa(fallo=RuntimeError("detalle-interno-secreto"))
        control, _v, _t = _controlador(fachada)
        with caplog.at_level(logging.ERROR):
            control.begin_create()
            await asyncio.sleep(0)
        assert "detalle-interno-secreto" not in caplog.text
        assert "RuntimeError" in caplog.text  # solo el TIPO

    async def test_snapshot_repr_sin_contenido(self) -> None:
        fachada = _FachadaFalsa()
        control, vista, _t = _controlador(fachada)
        control.begin_create()
        await asyncio.sleep(0)
        texto = repr(vista.snapshots[-1])
        assert ZONA not in texto or "contexto" not in texto.lower()
        assert "ahora_local" not in texto
        control._detener_contexto()
