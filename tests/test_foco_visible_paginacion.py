"""PV-4 (consolidación pre-voz): el destino del foco de una pista de
paginación queda A LA VISTA. Defecto: `setFocus()` programático no desplaza
un `QScrollArea`; tras «Cargar más» en una lista larga a 900×600, la primera
fila nueva (o el control, tras un fallo) recibía el foco fuera de la ventana:
el lector la anunciaba pero nada se veía y Tab seguía desde un punto
invisible. Ahora la vista asegura la visibilidad del destino de la pista.
Las transiciones de estado (acceso, detalle, editor, confirmación) no
cambian: las escenas selladas no usan pistas."""

from __future__ import annotations

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import QPoint  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from asuna.interfaces.desktop.controllers.memory import MemoryGroupView  # noqa: E402
from asuna.interfaces.desktop.views.memory import MemoryView  # noqa: E402
from asuna.interfaces.desktop.views.reminders import RemindersView  # noqa: E402
from test_desktop_memory_view import snap  # noqa: E402
from test_paginacion_vista import (  # noqa: E402
    boton_cargar,
    fila_recordatorio,
    filas_memoria,
    pag,
    snap_tablero,
)


def _settle() -> None:
    """Tres pasadas: la geometría de filas recién anexadas dentro del
    QScrollArea se asienta en DOS (LayoutRequest en cascada; el área
    redimensiona su contenido en la segunda) y la tercera procesa el último
    reintento diferido del desplazamiento."""
    for _ in range(3):
        QApplication.processEvents()


def _visible_en(view, widget) -> bool:  # noqa: ANN001
    viewport = view._scroll.viewport()
    arriba = widget.mapTo(viewport, QPoint(0, 0)).y()
    return 0 <= arriba and arriba + widget.height() <= viewport.height()


def _memoria(n: int, **kw):  # noqa: ANN202
    base = dict(
        grupos=(MemoryGroupView(categoria="Cotidiano", filas=filas_memoria(n), total=130),),
        paginacion=pag(cargados=n, paginas=max(1, n // 50)),
    )
    base.update(kw)
    return snap(**base)


class TestMemoria:
    def test_primera_fila_nueva_queda_a_la_vista_a_900x600(self, qtbot) -> None:  # noqa: ANN001
        view = MemoryView()
        qtbot.addWidget(view)
        view.resize(900, 600)
        view.show()
        view.render(_memoria(50))
        _settle()
        assert view._scroll.verticalScrollBar().value() == 0
        view.render(_memoria(100, foco="fila:m0050"))
        _settle()
        fw = view.focusWidget()
        assert fw is not None and fw.property("memoria_fila") == "m0050"
        assert view._scroll.verticalScrollBar().value() > 0
        assert _visible_en(view, fw)

    def test_control_tras_fallo_queda_a_la_vista(self, qtbot) -> None:  # noqa: ANN001
        view = MemoryView()
        qtbot.addWidget(view)
        view.resize(900, 600)
        view.show()
        view.render(_memoria(50))
        _settle()
        view.render(_memoria(
            50, paginacion=pag(aviso="No pude cargar más recuerdos."), foco="cargar_mas",
        ))
        _settle()
        boton = boton_cargar(view)
        assert view.focusWidget() is boton
        assert _visible_en(view, boton)

    def test_sin_pista_no_se_desplaza(self, qtbot) -> None:  # noqa: ANN001
        view = MemoryView()
        qtbot.addWidget(view)
        view.resize(900, 600)
        view.show()
        view.render(_memoria(100))
        _settle()
        assert view._scroll.verticalScrollBar().value() == 0


class TestRecordatorios:
    def test_primera_fila_nueva_queda_a_la_vista_a_900x600(self, qtbot) -> None:  # noqa: ANN001
        view = RemindersView()
        qtbot.addWidget(view)
        view.resize(900, 600)
        view.show()
        view.render(snap_tablero())
        _settle()
        assert view._scroll.verticalScrollBar().value() == 0
        view.render(snap_tablero(
            pendientes=tuple(fila_recordatorio(i, "delivered") for i in range(60)),
            hoy=tuple(fila_recordatorio(100 + i) for i in range(30)),
            proximos=tuple(fila_recordatorio(200 + i) for i in range(10)),
            paginacion=pag(cargados=100, total=120, paginas=2),
            foco="fila:r0050",
        ))
        _settle()
        fw = view.focusWidget()
        assert fw is not None and fw.property("recordatorio_fila") == "r0050"
        assert view._scroll.verticalScrollBar().value() > 0
        assert _visible_en(view, fw)

    def test_control_cargando_queda_a_la_vista(self, qtbot) -> None:  # noqa: ANN001
        view = RemindersView()
        qtbot.addWidget(view)
        view.resize(900, 600)
        view.show()
        view.render(snap_tablero())
        _settle()
        view.render(snap_tablero(
            paginacion=pag(cargados=50, total=120, cargando=True, puede_cargar=False),
            foco="cargar_mas",
        ))
        _settle()
        boton = boton_cargar(view)
        assert view.focusWidget() is boton
        assert _visible_en(view, boton)
