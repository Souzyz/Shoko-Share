"""PV-2 (consolidación pre-voz): controladores de Memoria y Recordatorios con
paginación REAL. La primera visita carga UNA página; «Cargar más» pide la
siguiente con el cursor vigente (sin duplicados, en orden, foco a la primera
fila nueva); un segundo clic mientras carga se ignora; una página tardía
(oculto o recargado) jamás se aplica; un refresco tras una mutación recarga
desde la primera página conservando las páginas expandidas; un fallo de página
conserva lo cargado y permite reintentar; bajo editor/tarjetas no se pagina.
"""

from __future__ import annotations

import asyncio

import pytest

from asuna.interfaces.desktop.controllers.memory import MemoryState
from asuna.interfaces.desktop.controllers.reminders import RemindersState
from asuna.interfaces.presentation.dtos import (
    TAMANO_PAGINA,
    MemoriaCursorDTO,
    MemoryGroupDTO,
    MemoryInventoryPageDTO,
    MemoryRowDTO,
    RecordatorioCursorDTO,
    ReminderCardDTO,
    RemindersBoardPageDTO,
)
from asuna.interfaces.presentation.events import EventKind
from asuna.interfaces.presentation.refs import CandidateRef
from test_desktop_memory_controller import FakeFacade as MemoryFake
from test_desktop_memory_controller import build as build_memory
from test_desktop_memory_controller import drain as drain_memory
from test_desktop_reminders_controller import FakeFacade as RemindersFake
from test_desktop_reminders_controller import build as build_reminders
from test_desktop_reminders_controller import rcard, rref

PAGINA = TAMANO_PAGINA
REF_ISO = "2026-07-21T16:30:00+00:00"


async def pasos(n: int = 40) -> None:
    """Deja avanzar el bucle SIN esperar tareas: una página con la compuerta
    cerrada debe quedar pendiente a propósito (el `drain` de recordatorios
    espera a todas las tareas y se quedaría bloqueado)."""
    for _ in range(n):
        await asyncio.sleep(0)


# --------------------------------------------------------------------------
# Dobles de fachada que sirven páginas
# --------------------------------------------------------------------------


def fila_memoria(i: int, categoria: str) -> MemoryRowDTO:
    return MemoryRowDTO(
        candidate=CandidateRef(
            memory_id=f"m{i:04d}", row_version=0, sensitivity="everyday",
            category=categoria,
        ),
        etiqueta=f"etiqueta {i}", protegido=False, fecha_iso="2026-07-12",
    )


class PagedMemoryFacade(MemoryFake):
    """`n` recuerdos everyday (los primeros `corte` cotidianos, el resto salud)
    servidos por páginas keyset de `TAMANO_PAGINA`. El cursor es el id de la
    última fila entregada (ids con relleno: orden lexicográfico = numérico)."""

    def __init__(self, n: int = 130, corte: int = 70) -> None:
        super().__init__()
        self.filas = [
            fila_memoria(i, "cotidiano" if i < corte else "salud") for i in range(n)
        ]
        self.page_calls: list[str | None] = []
        self.page_gate: asyncio.Event | None = None  # solo páginas con cursor
        self.fail_offset: int | None = None

    async def get_memory_inventory_page(self, profile=None, cursor=None):  # noqa: ANN001
        self.calls["inventory"] += 1
        self.page_calls.append(None if cursor is None else cursor.memory_id)
        if cursor is not None and self.page_gate is not None:
            await self.page_gate.wait()
        offset = 0 if cursor is None else sum(
            1 for f in self.filas if f.candidate.memory_id <= cursor.memory_id
        )
        if self.fail_offset is not None and offset == self.fail_offset:
            raise RuntimeError("página boom")
        tramo = self.filas[offset:offset + PAGINA]
        grupos: list[tuple[str, list[MemoryRowDTO]]] = []
        for f in tramo:
            cat = f.candidate.category
            if grupos and grupos[-1][0] == cat:
                grupos[-1][1].append(f)
            else:
                grupos.append((cat, [f]))
        totales: dict[str, int] = {}
        for f in self.filas:
            totales[f.candidate.category] = totales.get(f.candidate.category, 0) + 1
        siguiente = None
        if offset + PAGINA < len(self.filas):
            siguiente = MemoriaCursorDTO(
                rango=0, updated_at_iso="2026-07-12T00:00:00+00:00",
                memory_id=tramo[-1].candidate.memory_id,
            )
        return MemoryInventoryPageDTO(
            grupos=tuple(
                MemoryGroupDTO(categoria=c, total=totales[c], filas=tuple(fs))
                for c, fs in grupos
            ),
            totales=totales, total=len(self.filas), cursor_siguiente=siguiente,
        )


def ids_memoria(snapshot) -> list[str]:  # noqa: ANN001
    return [f.candidate.memory_id for g in snapshot.grupos for f in g.filas]


def tarjeta(i: int, seccion: int) -> ReminderCardDTO:
    estado = "delivered" if seccion == 0 else "scheduled"
    return rcard(f"r{i:04d}", estado=estado, atrasado=(seccion == 0))


class PagedRemindersFacade(RemindersFake):
    """Tablero de pendientes/hoy/próximos servido por páginas keyset; el
    historial (1 terminado) viaja solo con la primera página."""

    def __init__(self, n_pend: int = 60, n_hoy: int = 30, n_prox: int = 30) -> None:
        super().__init__()
        self.filas: list[tuple[ReminderCardDTO, int]] = []
        i = 0
        for seccion, n in ((0, n_pend), (1, n_hoy), (2, n_prox)):
            for _ in range(n):
                self.filas.append((tarjeta(i, seccion), seccion))
                i += 1
        self.historial = (rcard("h0001", estado="completed"),)
        self.page_calls: list[str | None] = []
        self.page_gate: asyncio.Event | None = None
        self.fail_offset: int | None = None

    async def get_reminders_board_page(self, cursor=None):  # noqa: ANN001
        self.calls["board"] += 1
        self.page_calls.append(None if cursor is None else cursor.reminder_id)
        if cursor is not None and self.page_gate is not None:
            await self.page_gate.wait()
        offset = 0 if cursor is None else sum(
            1 for c, _ in self.filas if c.reminder_id <= cursor.reminder_id
        )
        if self.fail_offset is not None and offset == self.fail_offset:
            raise RuntimeError("página boom")
        tramo = self.filas[offset:offset + PAGINA]
        secciones: tuple[list, list, list] = ([], [], [])
        for c, s in tramo:
            secciones[s].append(c)
        totales = tuple(sum(1 for _, s in self.filas if s == k) for k in range(3))
        siguiente = None
        if offset + PAGINA < len(self.filas):
            c, s = tramo[-1]
            siguiente = RecordatorioCursorDTO(
                seccion=s, nf="~", reminder_id=c.reminder_id, referencia_iso=REF_ISO,
            )
        primera = cursor is None
        return RemindersBoardPageDTO(
            pendientes=tuple(secciones[0]), hoy=tuple(secciones[1]),
            proximos=tuple(secciones[2]), total_activos=len(self.filas),
            totales=totales, cursor_siguiente=siguiente, referencia_iso=REF_ISO,
            historial=self.historial if primera else (),
            historial_total=len(self.historial) if primera else 0,
        )


def ids_tablero(snapshot) -> list[str]:  # noqa: ANN001
    return [
        i.reminder_id
        for i in (*snapshot.pendientes, *snapshot.hoy, *snapshot.proximos)
    ]


async def memoria_visible(f: PagedMemoryFacade):
    ctrl, view, tr, clock = build_memory(f)
    ctrl.start()
    ctrl.on_shown()
    await drain_memory(tr)
    return ctrl, view, tr


async def tablero_visible(f: PagedRemindersFacade):
    ctrl, view, tr = build_reminders(f)
    ctrl.start()
    ctrl.on_shown()
    await pasos()
    return ctrl, view, tr


# --------------------------------------------------------------------------
# Memoria
# --------------------------------------------------------------------------


class TestMemoriaPaginada:
    @pytest.mark.asyncio
    async def test_primera_visita_carga_una_sola_pagina(self) -> None:
        f = PagedMemoryFacade()
        ctrl, view, tr = await memoria_visible(f)
        assert f.page_calls == [None]
        s = view.last
        p = s.paginacion
        assert (p.cargados, p.total, p.hay_mas, p.paginas, p.cargando) == (
            50, 130, True, 1, False,
        )
        assert p.puede_cargar and p.restantes == 80 and p.aviso is None
        # El contexto habla del TOTAL real, no de lo cargado.
        assert s.contexto == "Cuido 130 recuerdos tuyos, cifrados."
        assert [(g.categoria, len(g.filas), g.total) for g in s.grupos] == [
            ("Cotidiano", 50, 70)
        ]
        assert ids_memoria(s) == [f"m{i:04d}" for i in range(50)]

    @pytest.mark.asyncio
    async def test_cargar_mas_anexa_en_orden_sin_duplicados_y_enfoca(self) -> None:
        f = PagedMemoryFacade()
        ctrl, view, tr = await memoria_visible(f)
        ctrl.load_more()
        s = view.last  # render inmediato: cargando, foco conservado en el control
        assert s.paginacion.cargando and s.foco == "cargar_mas"
        assert not s.paginacion.puede_cargar
        await drain_memory(tr)
        s = view.last
        assert f.page_calls == [None, "m0049"]
        assert (s.paginacion.cargados, s.paginacion.paginas, s.paginacion.hay_mas) == (
            100, 2, True,
        )
        assert s.foco == "fila:m0050"  # la primera fila NUEVA recibe el foco
        # La categoría que continúa en la página siguiente se funde en un grupo.
        assert [(g.categoria, len(g.filas), g.total) for g in s.grupos] == [
            ("Cotidiano", 70, 70), ("Salud", 30, 60),
        ]
        assert ids_memoria(s) == [f"m{i:04d}" for i in range(100)]
        ctrl.load_more()
        await drain_memory(tr)
        s = view.last
        assert (s.paginacion.cargados, s.paginacion.paginas, s.paginacion.hay_mas) == (
            130, 3, False,
        )
        assert not s.paginacion.puede_cargar and s.foco == "fila:m0100"
        assert len(set(ids_memoria(s))) == 130
        n = len(f.page_calls)
        ctrl.load_more()  # sin cursor: no hay consulta
        await drain_memory(tr)
        assert len(f.page_calls) == n

    @pytest.mark.asyncio
    async def test_segundo_clic_mientras_carga_se_ignora(self) -> None:
        f = PagedMemoryFacade()
        f.page_gate = asyncio.Event()
        ctrl, view, tr = await memoria_visible(f)
        ctrl.load_more()
        ctrl.load_more()
        await drain_memory(tr)
        assert f.page_calls == [None, "m0049"]
        f.page_gate.set()
        await drain_memory(tr)
        assert view.last.paginacion.cargados == 100
        assert len(set(ids_memoria(view.last))) == 100

    @pytest.mark.asyncio
    async def test_pagina_tardia_tras_ocultar_se_descarta(self) -> None:
        f = PagedMemoryFacade()
        f.page_gate = asyncio.Event()
        ctrl, view, tr = await memoria_visible(f)
        ctrl.load_more()
        await drain_memory(tr)
        renders = len(view.snapshots)
        ctrl.on_hidden()
        f.page_gate.set()
        await drain_memory(tr)
        assert len(view.snapshots) == renders  # nada se renderiza oculta
        assert ctrl._grupos == () and not ctrl._cargando_mas
        # La visita siguiente empieza con UNA sola página.
        ctrl.on_shown()
        await drain_memory(tr)
        assert f.page_calls[-1] is None
        assert (view.last.paginacion.cargados, view.last.paginacion.paginas) == (50, 1)

    @pytest.mark.asyncio
    async def test_pagina_tardia_tras_refresco_se_descarta(self) -> None:
        f = PagedMemoryFacade()
        f.page_gate = asyncio.Event()
        ctrl, view, tr = await memoria_visible(f)
        ctrl.load_more()
        await drain_memory(tr)
        assert f.page_calls == [None, "m0049"]
        f.events.emit(EventKind.MEMORY_CHANGED, None)  # refresco: nueva generación
        await drain_memory(tr)
        assert f.page_calls == [None, "m0049", None]
        f.page_gate.set()  # la página vieja llega tarde
        await drain_memory(tr)
        s = view.last
        assert (s.paginacion.cargados, s.paginacion.paginas) == (50, 1)
        assert not s.paginacion.cargando and s.paginacion.puede_cargar
        assert len(f.page_calls) == 3

    @pytest.mark.asyncio
    async def test_refresco_conserva_paginas_expandidas_y_refleja_mutacion(self) -> None:
        f = PagedMemoryFacade()
        ctrl, view, tr = await memoria_visible(f)
        ctrl.load_more()
        await drain_memory(tr)
        assert view.last.paginacion.cargados == 100
        f.filas.pop(10)  # un recuerdo desapareció desde otra superficie
        f.events.emit(EventKind.MEMORY_CHANGED, None)
        await drain_memory(tr)
        s = view.last
        # Recarga desde la primera página y sigue hasta las 2 expandidas.
        assert f.page_calls[-2:] == [None, "m0050"]
        assert (s.paginacion.cargados, s.paginacion.paginas, s.paginacion.total) == (
            100, 2, 129,
        )
        ids = ids_memoria(s)
        assert "m0010" not in ids and "m0100" in ids and len(set(ids)) == 100
        assert s.contexto == "Cuido 129 recuerdos tuyos, cifrados."

    @pytest.mark.asyncio
    async def test_fallo_de_pagina_conserva_lo_cargado_y_permite_reintentar(self) -> None:
        f = PagedMemoryFacade()
        f.fail_offset = 50
        ctrl, view, tr = await memoria_visible(f)
        ctrl.load_more()
        await drain_memory(tr)
        s = view.last
        assert s.paginacion.aviso == "No pude cargar más recuerdos."
        assert (s.paginacion.cargados, s.paginacion.hay_mas) == (50, True)
        assert s.estado is MemoryState.READY and s.foco == "cargar_mas"
        assert s.paginacion.puede_cargar and not s.paginacion.cargando
        f.fail_offset = None
        ctrl.load_more()
        await drain_memory(tr)
        s = view.last
        assert s.paginacion.aviso is None and s.paginacion.cargados == 100

    @pytest.mark.asyncio
    async def test_bloqueado_bajo_editor_y_permitido_con_detalle(self) -> None:
        f = PagedMemoryFacade()
        ctrl, view, tr = await memoria_visible(f)
        ctrl.reveal("m0001")
        await drain_memory(tr)
        assert view.last.estado is MemoryState.REVEALED
        assert view.last.paginacion.puede_cargar
        ctrl.begin_correction()
        assert view.last.estado is MemoryState.EDITING
        assert not view.last.paginacion.puede_cargar
        n = len(f.page_calls)
        ctrl.load_more()
        await drain_memory(tr)
        assert len(f.page_calls) == n  # ignorado bajo el editor
        ctrl.cancel_editor()
        assert view.last.estado is MemoryState.REVEALED
        ctrl.load_more()
        await drain_memory(tr)
        s = view.last
        assert s.paginacion.cargados == 100
        assert s.estado is MemoryState.REVEALED and s.detalle is not None

    @pytest.mark.asyncio
    async def test_olvido_recarga_conservando_paginas(self) -> None:
        f = PagedMemoryFacade()
        ctrl, view, tr = await memoria_visible(f)
        ctrl.load_more()
        await drain_memory(tr)
        ctrl.reveal("m0000")
        await drain_memory(tr)
        ctrl.begin_forget()
        ctrl.confirm_forget()
        f.filas.pop(0)  # el olvido real quita la fila antes de la recarga
        await drain_memory(tr)
        s = view.last
        assert s.estado is MemoryState.READY and s.aviso == "Listo, lo olvidé."
        assert (s.paginacion.cargados, s.paginacion.paginas) == (100, 2)
        ids = ids_memoria(s)
        assert "m0000" not in ids and "m0100" in ids and len(set(ids)) == 100

    @pytest.mark.asyncio
    async def test_repr_sin_contenido(self) -> None:
        f = PagedMemoryFacade()
        ctrl, view, tr = await memoria_visible(f)
        blob = repr(view.last) + repr(view.last.paginacion) + repr(ctrl._paginas)
        assert "etiqueta" not in blob
        assert "cargados=50" in repr(view.last.paginacion) or "cargados=50" in blob


# --------------------------------------------------------------------------
# Recordatorios
# --------------------------------------------------------------------------


class TestRecordatoriosPaginados:
    @pytest.mark.asyncio
    async def test_primera_visita_carga_una_sola_pagina(self) -> None:
        f = PagedRemindersFacade()
        ctrl, view, tr = await tablero_visible(f)
        assert f.page_calls == [None]
        s = view.last
        assert (len(s.pendientes), len(s.hoy), len(s.proximos)) == (50, 0, 0)
        assert s.totales == (60, 30, 30)  # totales REALES por sección
        assert (len(s.historial), s.historial_total) == (1, 1)
        p = s.paginacion
        assert (p.cargados, p.total, p.hay_mas, p.paginas) == (50, 120, True, 1)
        assert p.puede_cargar and p.restantes == 70

    @pytest.mark.asyncio
    async def test_cargar_mas_completa_secciones_sin_duplicados(self) -> None:
        f = PagedRemindersFacade()
        ctrl, view, tr = await tablero_visible(f)
        ctrl.load_more()
        s = view.last
        assert s.paginacion.cargando and s.foco == "cargar_mas"
        await pasos()
        s = view.last
        assert f.page_calls == [None, "r0049"]
        assert (len(s.pendientes), len(s.hoy), len(s.proximos)) == (60, 30, 10)
        assert s.foco == "fila:r0050"
        assert (len(s.historial), s.historial_total) == (1, 1)  # sigue el de la 1.ª
        ctrl.load_more()
        await pasos()
        s = view.last
        assert (len(s.pendientes), len(s.hoy), len(s.proximos)) == (60, 30, 30)
        assert not s.paginacion.hay_mas and s.paginacion.paginas == 3
        ids = ids_tablero(s)
        assert ids == [f"r{i:04d}" for i in range(120)]
        n = len(f.page_calls)
        ctrl.load_more()
        await pasos()
        assert len(f.page_calls) == n

    @pytest.mark.asyncio
    async def test_segundo_clic_mientras_carga_se_ignora(self) -> None:
        f = PagedRemindersFacade()
        f.page_gate = asyncio.Event()
        ctrl, view, tr = await tablero_visible(f)
        ctrl.load_more()
        ctrl.load_more()
        await pasos()
        assert f.page_calls == [None, "r0049"]
        f.page_gate.set()
        await pasos()
        assert view.last.paginacion.cargados == 100

    @pytest.mark.asyncio
    async def test_pagina_tardia_tras_ocultar_se_descarta(self) -> None:
        f = PagedRemindersFacade()
        f.page_gate = asyncio.Event()
        ctrl, view, tr = await tablero_visible(f)
        ctrl.load_more()
        await pasos()
        renders = len(view.snapshots)
        ctrl.on_hidden()
        f.page_gate.set()
        await pasos()
        assert len(view.snapshots) == renders
        assert ctrl._board is None and not ctrl._cargando_mas
        ctrl.on_shown()
        await pasos()
        assert f.page_calls[-1] is None
        assert (view.last.paginacion.cargados, view.last.paginacion.paginas) == (50, 1)

    @pytest.mark.asyncio
    async def test_pagina_tardia_tras_refresco_se_descarta(self) -> None:
        f = PagedRemindersFacade()
        f.page_gate = asyncio.Event()
        ctrl, view, tr = await tablero_visible(f)
        ctrl.load_more()
        await pasos()
        f.events.emit(EventKind.REMINDERS_CHANGED, None)
        await pasos()
        assert f.page_calls == [None, "r0049", None]
        f.page_gate.set()
        await pasos()
        s = view.last
        assert (s.paginacion.cargados, s.paginacion.paginas) == (50, 1)
        assert not s.paginacion.cargando and s.paginacion.puede_cargar
        assert len(f.page_calls) == 3

    @pytest.mark.asyncio
    async def test_mutacion_recarga_conservando_paginas(self) -> None:
        f = PagedRemindersFacade()
        ctrl, view, tr = await tablero_visible(f)
        ctrl.load_more()
        await pasos()
        assert view.last.paginacion.cargados == 100
        ctrl.complete(rref("r0000", version=1, estado="delivered"))
        f.filas.pop(0)  # completado: sale del tablero activo
        await pasos()
        s = view.last
        assert s.estado is RemindersState.READY
        assert f.page_calls[-2:] == [None, "r0050"]
        assert (s.paginacion.cargados, s.paginacion.paginas, s.paginacion.total) == (
            100, 2, 119,
        )
        ids = ids_tablero(s)
        assert "r0000" not in ids and "r0100" in ids and len(set(ids)) == 100
        assert s.totales == (59, 30, 30)

    @pytest.mark.asyncio
    async def test_fallo_de_pagina_conserva_lo_cargado_y_permite_reintentar(self) -> None:
        f = PagedRemindersFacade()
        f.fail_offset = 50
        ctrl, view, tr = await tablero_visible(f)
        ctrl.load_more()
        await pasos()
        s = view.last
        assert s.paginacion.aviso == "No pude cargar más recordatorios."
        assert (s.paginacion.cargados, s.paginacion.hay_mas) == (50, True)
        assert s.estado is RemindersState.READY and s.foco == "cargar_mas"
        f.fail_offset = None
        ctrl.load_more()
        await pasos()
        assert view.last.paginacion.aviso is None
        assert view.last.paginacion.cargados == 100

    @pytest.mark.asyncio
    async def test_bloqueado_bajo_editor(self) -> None:
        f = PagedRemindersFacade()
        ctrl, view, tr = await tablero_visible(f)
        ctrl.begin_create()
        assert view.last.estado is RemindersState.EDITING
        assert not view.last.paginacion.puede_cargar
        n = len(f.page_calls)
        ctrl.load_more()
        await pasos()
        assert len(f.page_calls) == n
        ctrl.cancel_editor()
        assert view.last.paginacion.puede_cargar
        ctrl.load_more()
        await pasos()
        assert view.last.paginacion.cargados == 100
        await ctrl.aclose()

    @pytest.mark.asyncio
    async def test_repr_sin_contenido(self) -> None:
        f = PagedRemindersFacade()
        ctrl, view, tr = await tablero_visible(f)
        blob = repr(view.last) + repr(view.last.paginacion) + repr(ctrl._board)
        assert "CONTENIDO" not in blob and "paginas=1" in blob
