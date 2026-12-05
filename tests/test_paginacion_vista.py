"""PV-2 (consolidación pre-voz): «Cargar más» en las vistas Qt de Memoria y
Recordatorios, y su cableado por los binders.

Accesibilidad vinculante: ratón y teclado (Espacio y Enter), objetivo ≥ 32 px,
nombre accesible con la cantidad a la vista y la restante, foco conservado en
el control mientras carga y llevado a la primera fila nueva al llegar la
página, estados (adicional, cargando, error, final), sin scroll horizontal a
900×600 y purga del anuncio. Un inventario de una sola página no cambia.
"""

from __future__ import annotations

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QApplication,
    QFrame,
    QLabel,
    QPushButton,
    QWidget,
)

from asuna.interfaces.desktop.controllers.memory import (  # noqa: E402
    MemoryGroupView,
    MemoryState,
)
from asuna.interfaces.desktop.controllers.paginacion import PaginacionView  # noqa: E402
from asuna.interfaces.desktop.controllers.reminders import (  # noqa: E402
    ReminderItemView,
    RemindersSnapshot,
    RemindersState,
)
from asuna.interfaces.desktop.memory_binder import MemoryBinder  # noqa: E402
from asuna.interfaces.desktop.reminders_binder import RemindersBinder  # noqa: E402
from asuna.interfaces.desktop.views.memory import MemoryView  # noqa: E402
from asuna.interfaces.desktop.views.reminders import RemindersView  # noqa: E402
from asuna.interfaces.desktop.widgets import metricas  # noqa: E402
from asuna.interfaces.desktop.widgets.paginacion import BotonCargarMas  # noqa: E402
from test_desktop_memory_view import item, snap  # noqa: E402


def filas_memoria(n: int, desde: int = 0):  # noqa: ANN201
    return tuple(
        item(f"m{i:04d}", etiqueta=f"etiqueta {i}") for i in range(desde, desde + n)
    )


def pag(**kw) -> PaginacionView:
    base = dict(
        cargados=50, total=130, hay_mas=True, cargando=False, aviso=None,
        paginas=1, puede_cargar=True,
    )
    base.update(kw)
    return PaginacionView(**base)


def boton_cargar(view) -> BotonCargarMas | None:  # noqa: ANN001
    return next(iter(view.findChildren(BotonCargarMas)), None)


def bloque(view) -> QWidget | None:  # noqa: ANN001
    return next(
        (w for w in view.findChildren(QWidget) if w.objectName() == "paginacion"),
        None,
    )


def textos(view) -> list[str]:  # noqa: ANN001
    return [lbl.text() for lbl in view.findChildren(QLabel)]


def fila_recordatorio(i: int, estado: str = "scheduled") -> ReminderItemView:
    return ReminderItemView(
        reminder_id=f"r{i:04d}", row_version=1, contenido=f"CONTENIDO {i}",
        cuando="hoy · 17:00", recurrencia="una sola vez", estado=estado,
        atrasado=(estado == "delivered"), puede_completar=True,
        puede_editar=True, puede_cancelar=True,
    )


def settle() -> None:
    QApplication.processEvents()


# --------------------------------------------------------------------------
# Memoria
# --------------------------------------------------------------------------


class TestMemoriaCargarMas:
    def test_una_sola_pagina_no_cambia_la_vista(self, qtbot) -> None:  # noqa: ANN001
        view = MemoryView()
        qtbot.addWidget(view)
        view.render(snap(grupos=(
            MemoryGroupView(categoria="Cotidiano", filas=filas_memoria(2)),
        )))
        assert boton_cargar(view) is None and bloque(view) is None
        assert "COTIDIANO · 2" in textos(view)
        assert "Ya están todos tus recuerdos." not in textos(view)

    def test_boton_accesible_por_raton_y_teclado(self, qtbot) -> None:  # noqa: ANN001
        view = MemoryView()
        qtbot.addWidget(view)
        view.show()
        view.render(snap(
            grupos=(MemoryGroupView(
                categoria="Cotidiano", filas=filas_memoria(50), total=70,
            ),),
            paginacion=pag(),
        ))
        btn = boton_cargar(view)
        assert btn is not None and btn.isEnabled()
        assert btn.text() == "Cargar más"
        assert btn.minimumHeight() >= metricas.OBJETIVO_MINIMO
        assert btn.minimumWidth() >= 96
        assert btn.focusPolicy() & Qt.FocusPolicy.TabFocus
        assert btn.accessibleName() == (
            "Cargar más recuerdos. 50 de 130 a la vista, 80 por cargar."
        )
        assert "50 de 130" in textos(view)
        assert "COTIDIANO · 70" in textos(view)  # total REAL de la categoría
        emitidos: list[int] = []
        view.load_more_requested.connect(lambda: emitidos.append(1))
        btn.click()
        assert emitidos == [1]
        btn.setFocus()
        settle()
        QTest.keyClick(btn, Qt.Key.Key_Return)
        assert len(emitidos) == 2
        QTest.keyClick(btn, Qt.Key.Key_Space)
        assert len(emitidos) == 3
        QTest.keyClick(btn, Qt.Key.Key_Enter)
        assert len(emitidos) == 4

    def test_cargando_conserva_el_foco_en_el_control(self, qtbot) -> None:  # noqa: ANN001
        view = MemoryView()
        qtbot.addWidget(view)
        view.show()
        view.render(snap(
            grupos=(MemoryGroupView(
                categoria="Cotidiano", filas=filas_memoria(50), total=70,
            ),),
            paginacion=pag(cargando=True, puede_cargar=False),
            foco="cargar_mas",
        ))
        settle()
        btn = boton_cargar(view)
        assert btn is not None
        assert btn.text() == "Cargando…"
        assert btn.accessibleName() == "Cargando más recuerdos"
        assert btn.isEnabled()  # sigue enfocable: el foco no se pierde
        assert view.focusWidget() is btn

    def test_foco_a_la_primera_fila_nueva(self, qtbot) -> None:  # noqa: ANN001
        view = MemoryView()
        qtbot.addWidget(view)
        view.show()
        view.render(snap(
            grupos=(MemoryGroupView(
                categoria="Cotidiano", filas=filas_memoria(100), total=130,
            ),),
            paginacion=pag(cargados=100, paginas=2),
            foco="fila:m0050",
        ))
        settle()
        fw = view.focusWidget()
        assert fw is not None and fw.property("memoria_fila") == "m0050"

    def test_error_de_pagina_aviso_y_reintento(self, qtbot) -> None:  # noqa: ANN001
        view = MemoryView()
        qtbot.addWidget(view)
        view.show()
        view.render(snap(
            grupos=(MemoryGroupView(
                categoria="Cotidiano", filas=filas_memoria(50), total=70,
            ),),
            paginacion=pag(aviso="No pude cargar más recuerdos."),
            foco="cargar_mas",
        ))
        settle()
        assert "No pude cargar más recuerdos." in textos(view)
        btn = boton_cargar(view)
        assert btn is not None and btn.isEnabled()
        assert view.focusWidget() is btn

    def test_final_solo_con_varias_paginas(self, qtbot) -> None:  # noqa: ANN001
        view = MemoryView()
        qtbot.addWidget(view)
        grupos = (MemoryGroupView(categoria="Cotidiano", filas=filas_memoria(3), total=3),)
        view.render(snap(grupos=grupos, paginacion=pag(
            cargados=3, total=3, hay_mas=False, paginas=3, puede_cargar=False,
        )))
        assert boton_cargar(view) is None
        assert "Ya están todos tus recuerdos." in textos(view)
        view.render(snap(grupos=grupos, paginacion=pag(
            cargados=3, total=3, hay_mas=False, paginas=1, puede_cargar=False,
        )))
        assert bloque(view) is None
        assert "Ya están todos tus recuerdos." not in textos(view)

    def test_bloqueado_bajo_editor(self, qtbot) -> None:  # noqa: ANN001
        view = MemoryView()
        qtbot.addWidget(view)
        view.render(snap(
            grupos=(MemoryGroupView(
                categoria="Cotidiano", filas=filas_memoria(50), total=70,
            ),),
            paginacion=pag(puede_cargar=False),
        ))
        btn = boton_cargar(view)
        assert btn is not None and not btn.isEnabled()

    def test_purga_borra_el_anuncio(self, qtbot) -> None:  # noqa: ANN001
        view = MemoryView()
        qtbot.addWidget(view)
        view.render(snap(
            grupos=(MemoryGroupView(
                categoria="Cotidiano", filas=filas_memoria(50), total=70,
            ),),
            paginacion=pag(),
        ))
        btn = boton_cargar(view)
        assert btn is not None and btn.accessibleName()
        view.purge()
        assert btn.accessibleName() == ""

    def test_sin_scroll_horizontal_a_900(self, qtbot) -> None:  # noqa: ANN001
        view = MemoryView()
        qtbot.addWidget(view)
        view.resize(900, 600)
        view.show()
        view.render(snap(
            grupos=(MemoryGroupView(
                categoria="Cotidiano", filas=filas_memoria(50), total=70,
            ),),
            paginacion=pag(aviso="No pude cargar más recuerdos."),
        ))
        settle()
        assert (
            view._scroll.horizontalScrollBarPolicy()
            == Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        b = bloque(view)
        assert b is not None and b.minimumSizeHint().width() <= 400


# --------------------------------------------------------------------------
# Recordatorios
# --------------------------------------------------------------------------


def snap_tablero(**kw) -> RemindersSnapshot:
    base = dict(
        estado=RemindersState.READY,
        pendientes=tuple(fila_recordatorio(i, "delivered") for i in range(50)),
        totales=(60, 30, 30),
        paginacion=pag(cargados=50, total=120),
        puede_crear=True,
        historial_total=3,
    )
    base.update(kw)
    return RemindersSnapshot(**base)


class TestRecordatoriosCargarMas:
    def test_contexto_usa_totales_reales(self, qtbot) -> None:  # noqa: ANN001
        view = RemindersView()
        qtbot.addWidget(view)
        view.render(snap_tablero())
        # Solo hay 50 pendientes cargados, pero la frase habla del tablero REAL.
        assert "Tienes 30 para hoy y 30 en camino." in textos(view)
        # Sin totales (conducta previa): cuenta lo que hay.
        view.render(RemindersSnapshot(
            estado=RemindersState.READY, hoy=(fila_recordatorio(1),),
        ))
        assert "Tienes 1 para hoy." in textos(view)

    def test_boton_accesible_entre_secciones_e_historial(self, qtbot) -> None:  # noqa: ANN001
        view = RemindersView()
        qtbot.addWidget(view)
        view.show()
        view.render(snap_tablero())
        btn = boton_cargar(view)
        assert btn is not None and btn.isEnabled()
        assert btn.minimumHeight() >= metricas.OBJETIVO_MINIMO
        assert btn.accessibleName() == (
            "Cargar más recordatorios. 50 de 120 a la vista, 70 por cargar."
        )
        assert "50 de 120" in textos(view)
        # El historial sigue disponible detrás del bloque de paginación.
        assert any(
            b.text() == "Mostrar historial · 3" for b in view.findChildren(QPushButton)
        )
        emitidos: list[int] = []
        view.load_more_requested.connect(lambda: emitidos.append(1))
        btn.click()
        QTest.keyClick(btn, Qt.Key.Key_Return)
        QTest.keyClick(btn, Qt.Key.Key_Space)
        assert len(emitidos) == 3

    def test_foco_primera_fila_nueva_una_sola_vez(self, qtbot) -> None:  # noqa: ANN001
        view = RemindersView()
        qtbot.addWidget(view)
        view.show()
        view.render(snap_tablero(foco="fila:r0002"))
        settle()
        fw = view.focusWidget()
        assert fw is not None and fw.property("recordatorio_fila") == "r0002"
        # Un re-render LOCAL (expansión de una fila) no vuelve a mover el foco.
        view._toggle_expand("r0000", "cancel")
        settle()
        fw = view.focusWidget()
        assert fw is None or fw.property("recordatorio_fila") != "r0002"

    def test_cargando_y_error(self, qtbot) -> None:  # noqa: ANN001
        view = RemindersView()
        qtbot.addWidget(view)
        view.show()
        view.render(snap_tablero(
            paginacion=pag(cargados=50, total=120, cargando=True, puede_cargar=False),
            foco="cargar_mas",
        ))
        settle()
        btn = boton_cargar(view)
        assert btn is not None and btn.text() == "Cargando…" and btn.isEnabled()
        assert btn.accessibleName() == "Cargando más recordatorios"
        assert view.focusWidget() is btn
        view.render(snap_tablero(
            paginacion=pag(cargados=50, total=120, aviso="No pude cargar más recordatorios."),
            foco="cargar_mas",
        ))
        settle()
        assert "No pude cargar más recordatorios." in textos(view)
        assert view.focusWidget() is boton_cargar(view)

    def test_final_solo_con_varias_paginas(self, qtbot) -> None:  # noqa: ANN001
        view = RemindersView()
        qtbot.addWidget(view)
        view.render(snap_tablero(paginacion=pag(
            cargados=50, total=50, hay_mas=False, paginas=2, puede_cargar=False,
        )))
        assert boton_cargar(view) is None
        assert "Ya están todos tus recordatorios activos." in textos(view)
        view.render(snap_tablero(paginacion=pag(
            cargados=50, total=50, hay_mas=False, paginas=1, puede_cargar=False,
        )))
        assert bloque(view) is None
        assert "Ya están todos tus recordatorios activos." not in textos(view)

    def test_purga_borra_el_anuncio(self, qtbot) -> None:  # noqa: ANN001
        view = RemindersView()
        qtbot.addWidget(view)
        view.render(snap_tablero())
        btn = boton_cargar(view)
        assert btn is not None and btn.accessibleName()
        view.purge()
        assert btn.accessibleName() == ""
        assert view._load_more_button is None

    def test_sin_scroll_horizontal_a_900(self, qtbot) -> None:  # noqa: ANN001
        view = RemindersView()
        qtbot.addWidget(view)
        view.resize(900, 600)
        view.show()
        view.render(snap_tablero(
            paginacion=pag(cargados=50, total=120, aviso="No pude cargar más recordatorios."),
        ))
        settle()
        assert (
            view._scroll.horizontalScrollBarPolicy()
            == Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        b = bloque(view)
        assert b is not None and b.minimumSizeHint().width() <= 400


# --------------------------------------------------------------------------
# Binders
# --------------------------------------------------------------------------


class Registro:
    """Controlador doble: cualquier acción registra su nombre."""

    def __init__(self) -> None:
        self.llamadas: list[str] = []

    def __getattr__(self, name: str):  # noqa: ANN204
        if name.startswith("_"):
            raise AttributeError(name)
        return lambda *args: self.llamadas.append(name)


class TestBinders:
    def test_memory_binder_cablea_cargar_mas(self, qtbot) -> None:  # noqa: ANN001
        view = MemoryView()
        qtbot.addWidget(view)
        reg = Registro()
        MemoryBinder(view).attach(reg)
        view.render(snap(
            grupos=(MemoryGroupView(
                categoria="Cotidiano", filas=filas_memoria(50), total=70,
            ),),
            paginacion=pag(),
        ))
        boton_cargar(view).click()
        assert reg.llamadas == ["load_more"]

    def test_reminders_binder_cablea_cargar_mas(self, qtbot) -> None:  # noqa: ANN001
        view = RemindersView()
        qtbot.addWidget(view)
        reg = Registro()
        RemindersBinder(view).attach(reg)
        view.render(snap_tablero())
        boton_cargar(view).click()
        assert reg.llamadas == ["load_more"]
        assert isinstance(boton_cargar(view), QFrame) is False  # es un botón
