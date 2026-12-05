"""PV-10 (auditoría pre-voz, A5/A7): las filas de cada página viven en su
propio TRAMO dentro de la tarjeta.

Defecto medido sobre `a7cf1b3`: aunque el render incremental ya anexaba solo
las filas nuevas, la primera pasada de eventos tras cada «Cargar más» crecía
linealmente con las filas cargadas (Memoria 243 → 1348 ms y Recordatorios
295 → 1221 ms de la página 2 a la 11, máquina en reposo): al crecer, la
tarjeta re-lay-outeaba TODAS sus filas. Con un tramo (QWidget sin marco ni
márgenes, mismo espaciado) por página, la tarjeta solo lay-outea el tramo
nuevo: ~45 ms constantes en el experimento de referencia (frente a 80 → 296
ms con filas sueltas). La geometría es idéntica: las 156 capturas selladas
siguen SHA-256 iguales.
"""

from __future__ import annotations

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import QCoreApplication, QEvent  # noqa: E402
from PySide6.QtWidgets import QApplication, QFrame, QVBoxLayout, QWidget  # noqa: E402

from asuna.interfaces.desktop.controllers.memory import MemoryGroupView  # noqa: E402
from asuna.interfaces.desktop.views.memory import MemoryView, _MemoryRow  # noqa: E402
from asuna.interfaces.desktop.views.reminders import RemindersView  # noqa: E402
from asuna.interfaces.desktop.widgets.cards import Card  # noqa: E402
from test_desktop_memory_view import snap  # noqa: E402
from test_paginacion_vista import fila_recordatorio, filas_memoria, pag, snap_tablero  # noqa: E402


def asentar() -> None:
    QApplication.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    QApplication.processEvents()


def _tramos(card: Card) -> list[QWidget]:
    """Items directos del cuerpo que son contenedores de tramo (QWidget plano
    con QVBoxLayout, sin nombre de objeto)."""
    out = []
    for i in range(card.body().count()):
        w = card.body().itemAt(i).widget()
        if w is not None and type(w) is QWidget and isinstance(w.layout(), QVBoxLayout):
            out.append(w)
    return out


def _filas_en(tramo: QWidget, tipo) -> list:  # noqa: ANN001
    lay = tramo.layout()
    return [
        lay.itemAt(i).widget() for i in range(lay.count())
        if isinstance(lay.itemAt(i).widget(), tipo)
    ]


class TestMemoria:
    def test_un_tramo_por_pagina_y_orden_intacto(self, qtbot) -> None:  # noqa: ANN001
        view = MemoryView()
        qtbot.addWidget(view)
        for k in range(1, 4):
            view.render(snap(
                grupos=(MemoryGroupView(categoria="Cotidiano", filas=filas_memoria(50 * k), total=300),),
                paginacion=pag(cargados=50 * k, total=300, paginas=k),
            ))
            asentar()
            card = view._group_cards["Cotidiano"]
            tramos = _tramos(card)
            assert len(tramos) == k, f"página {k}: {len(tramos)} tramos"
            # Cada tramo lleva exactamente su página (50 filas) y, salvo el
            # primero, empieza con un separador (misma geometría que antes).
            for j, tramo in enumerate(tramos):
                filas = _filas_en(tramo, _MemoryRow)
                assert len(filas) == 50
                primero = tramo.layout().itemAt(0).widget()
                assert isinstance(primero, _MemoryRow) if j == 0 else not isinstance(primero, _MemoryRow)
            ids = [w.property("memoria_fila") for w in view.findChildren(_MemoryRow)]
            assert ids == [f"m{i:04d}" for i in range(50 * k)]
        # Ritmo vertical uniforme entre filas consecutivas, cruzando tramos.
        filas = view.findChildren(_MemoryRow)
        pasos = {filas[i + 1].y() + filas[i + 1].parentWidget().y()
                 - (filas[i].y() + filas[i].parentWidget().y()) for i in (0, 48, 49, 99, 100)}
        assert len(pasos) == 1, pasos

    def test_el_tramo_no_cambia_la_geometria_de_una_sola_pagina(self, qtbot) -> None:  # noqa: ANN001
        view = MemoryView()
        qtbot.addWidget(view)
        view.render(snap(grupos=(MemoryGroupView(categoria="Cotidiano", filas=filas_memoria(3)),)))
        asentar()
        card = view._group_cards["Cotidiano"]
        tramo = _tramos(card)[0]
        assert tramo.contentsMargins().left() == 0 and tramo.contentsMargins().top() == 0
        assert tramo.layout().spacing() == card.body().spacing()
        assert tramo.objectName() == ""  # sin estilo propio: invisible para el QSS


class TestRecordatorios:
    def test_un_tramo_por_pagina_y_seccion_nueva(self, qtbot) -> None:  # noqa: ANN001
        view = RemindersView()
        qtbot.addWidget(view)
        view.render(snap_tablero())  # 50 pendientes
        asentar()
        view.render(snap_tablero(
            pendientes=tuple(fila_recordatorio(i, "delivered") for i in range(60)),
            hoy=tuple(fila_recordatorio(100 + i) for i in range(30)),
            proximos=tuple(fila_recordatorio(200 + i) for i in range(10)),
            paginacion=pag(cargados=100, total=120, paginas=2),
        ))
        asentar()
        pend = view._section_cards["PENDIENTES"]
        assert len(_tramos(pend)) == 2
        assert [len(_filas_en(t, QFrame)) for t in _tramos(pend)] == [50, 10]
        assert len(_tramos(view._section_cards["HOY"])) == 1
        assert len(_tramos(view._section_cards["PRÓXIMOS"])) == 1
        filas = [w for w in view.findChildren(QFrame) if w.objectName() == "reminderRow"]
        assert [w.property("recordatorio_fila") for w in filas[:60]] == [f"r{i:04d}" for i in range(60)]
        assert len(filas) == 100
