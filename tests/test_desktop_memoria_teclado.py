"""UI-4-A · el recorrido REAL con teclado por el inventario de Memoria.

Lo que faltaba por demostrar (precisión de la revisión de Pixel): el arnés
colocaba el foco en el paginador con `setFocus`, y eso no es LLEGAR con Tab.
Aquí el recorrido son eventos de teclado de Qt, desde un inicio conocido —el
encabezado «Memoria», que es el ancla de foco de la vista— y con un límite
finito de pasos. El orden esperado no lo inventa la prueba: es el ORDEN DE
LAYOUT, el mismo contrato que `composicion.focos_en_orden` declara para todas
las superficies, y la prueba lo lee de la vista en vez de escribirlo a mano.

No había fallo de producto: el recorrido pasaba antes de escribir esto. Estas
pruebas añaden cobertura, no corrigen conducta.
"""

from __future__ import annotations

import asyncio

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import QEvent, QPoint, Qt  # noqa: E402
from PySide6.QtGui import QImage  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication, QPushButton, QWidget  # noqa: E402

from asuna.interfaces.desktop import fake_facade  # noqa: E402
from asuna.interfaces.desktop.controllers.memory import (  # noqa: E402
    MemoryController,
    MemoryState,
)
from asuna.interfaces.desktop.main_window import MainWindow  # noqa: E402
from asuna.interfaces.desktop.memory_binder import MemoryBinder  # noqa: E402
from asuna.interfaces.desktop.views.memory import MemoryView, _MemoryRow  # noqa: E402
from asuna.interfaces.desktop.widgets.composicion import focos_en_orden  # noqa: E402
from asuna.interfaces.desktop.widgets.paginacion import BotonCargarMas  # noqa: E402
from test_desktop_memory_controller import FakeClock, Tracker, fake_delay  # noqa: E402
from test_paginacion_controladores import PagedMemoryFacade  # noqa: E402

_LIMITE = 400          # pasos de Tab como máximo: el recorrido es finito


def _asentar(veces: int = 4) -> None:
    """Procesa eventos Y cursa las destrucciones diferidas, como hace el bucle
    real. Sin lo segundo, un control retirado por un render —huérfano, con
    `deleteLater` pendiente— conserva el foco de la aplicación y el recorrido
    parece haberse salido de la vista cuando en el producto ya no existe."""
    for _ in range(veces):
        QApplication.processEvents()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def _activar(ventana: QWidget) -> None:
    """Sin ventana ACTIVA no hay foco real: `focusWidget()` acierta, pero Qt
    no mueve el foco con Tab ni pinta `:focus`. Con `offscreen`,
    `activateWindow()` no activa nada; la que sí funciona está marcada como
    obsoleta, así que se llama en silencio."""
    import warnings

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        QApplication.setActiveWindow(ventana)
    _asentar()


def _ventana(qtbot, escena: str, tamano=(900, 600)) -> MainWindow:  # noqa: ANN001
    ventana = MainWindow()
    qtbot.addWidget(ventana)
    ventana.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
    ventana.resize(*tamano)
    ventana.set_provider("local", "disponible")
    ventana.show()
    ventana.show_memory(getattr(fake_facade, escena)())
    _asentar(8)
    _activar(ventana)
    return ventana


def _paginador(vista: MemoryView) -> BotonCargarMas | None:
    return next(iter(vista.findChildren(BotonCargarMas)), None)


def _visible_en_vertical(vista: MemoryView, w: QWidget) -> bool:
    viewport = vista._scroll.viewport()                     # noqa: SLF001
    arriba = w.mapTo(viewport, QPoint(0, 0)).y()
    return 0 <= arriba and arriba + w.height() <= viewport.height()


def _recorrer(vista: MemoryView, *, hacia_atras: bool = False,
              limite: int = _LIMITE) -> tuple[list[QWidget], bool]:
    """Pulsa Tab (o Shift+Tab) desde el widget enfocado hasta llegar al
    paginador, salir de la vista o agotar el límite. Devuelve las paradas y si
    se llegó al paginador."""
    paradas: list[QWidget] = []
    modificador = (Qt.KeyboardModifier.ShiftModifier if hacia_atras
                   else Qt.KeyboardModifier.NoModifier)
    for _ in range(limite):
        actual = QApplication.focusWidget()
        if actual is None or not vista.isAncestorOf(actual):
            return paradas, False
        paradas.append(actual)
        if isinstance(actual, BotonCargarMas):
            return paradas, True
        QTest.keyClick(actual, Qt.Key.Key_Tab, modificador)
        _asentar()
    return paradas, False


def _desde_el_encabezado(vista: MemoryView) -> None:
    vista._built["encabezado"].setFocus(Qt.FocusReason.TabFocusReason)  # noqa: SLF001
    _asentar()


def _orden_del_contrato(vista: MemoryView) -> list[QWidget]:
    """El recorrido que el contrato de composición declara: orden de layout,
    leído de la columna de contenido. No lo escribe la prueba."""
    columna = vista._col.parentWidget()                     # noqa: SLF001
    return focos_en_orden(columna)


def _pintado(w: QWidget) -> QImage:
    imagen = QImage(w.size(), QImage.Format.Format_ARGB32)
    imagen.fill(0)
    w.render(imagen)
    return imagen


class TestLlegarConTab:
    """El paginador se ALCANZA con Tab, en el orden del contrato, y al llegar
    queda visible en vertical dentro del viewport."""

    @pytest.mark.parametrize("escena", ["memoria_paginada", "memoria_cargando_mas",
                                        "memoria_error_pagina"])
    @pytest.mark.parametrize("tamano", [(900, 600), (1366, 768)],
                             ids=["900", "1366"])
    def test_desde_el_encabezado_hasta_el_paginador(self, qtbot, escena, tamano) -> None:  # noqa: ANN001
        ventana = _ventana(qtbot, escena, tamano)
        vista = ventana.memory
        _desde_el_encabezado(vista)
        paradas, llego = _recorrer(vista)
        assert llego, f"no se llegó al paginador en {_LIMITE} pasos"
        assert 50 < len(paradas) < _LIMITE, len(paradas)
        # El orden es el del contrato de composición, no uno inventado aquí.
        esperado = _orden_del_contrato(vista)
        assert paradas == esperado[:len(paradas)], (
            "el recorrido con Tab no sigue el orden de layout")
        assert paradas[-1] is esperado[len(paradas) - 1]
        # Y al llegar, se ve entero en vertical.
        assert _visible_en_vertical(vista, paradas[-1]), (
            "el paginador recibe el foco fuera del viewport")

    def test_cada_parada_es_una_fila_o_una_accion_y_ninguna_se_salta(self, qtbot) -> None:  # noqa: ANN001
        """Por contrato, entre el encabezado y el paginador se pasa por CADA
        fila y por CADA acción, en ese orden, y por cada título de grupo."""
        ventana = _ventana(qtbot, "memoria_paginada")
        vista = ventana.memory
        _desde_el_encabezado(vista)
        paradas, llego = _recorrer(vista)
        assert llego
        filas = vista.findChildren(_MemoryRow)
        acciones = [b for b in vista.findChildren(QPushButton)
                    if b.property("accion_fila")]
        for fila, accion in zip(filas, acciones):
            i = paradas.index(fila)
            assert paradas[i + 1] is accion, "la acción no sigue a su fila"
        assert all(f in paradas for f in filas)

    def test_shift_tab_desde_el_paginador_vuelve_por_el_mismo_camino(self, qtbot) -> None:  # noqa: ANN001
        ventana = _ventana(qtbot, "memoria_paginada")
        vista = ventana.memory
        _desde_el_encabezado(vista)
        ida, llego = _recorrer(vista)
        assert llego
        QTest.keyClick(QApplication.focusWidget(), Qt.Key.Key_Tab,
                       Qt.KeyboardModifier.ShiftModifier)
        _asentar()
        assert QApplication.focusWidget() is ida[-2], (
            "Shift+Tab desde el paginador no vuelve a la última acción")
        # Y de vuelta hasta el encabezado, con las mismas paradas al revés.
        vuelta: list[QWidget] = []
        for _ in range(_LIMITE):
            actual = QApplication.focusWidget()
            vuelta.append(actual)
            if actual is ida[0]:
                break
            QTest.keyClick(actual, Qt.Key.Key_Tab, Qt.KeyboardModifier.ShiftModifier)
            _asentar()
        assert vuelta == list(reversed(ida[:-1]))

    def test_sin_paginador_el_recorrido_termina_en_la_ultima_accion(self, qtbot) -> None:  # noqa: ANN001
        """Lista completa: no hay paginador, así que la última parada dentro
        de la vista es la acción de la última fila, y después el foco sale."""
        ventana = _ventana(qtbot, "memoria_todo_cargado")
        vista = ventana.memory
        assert _paginador(vista) is None
        _desde_el_encabezado(vista)
        paradas, llego = _recorrer(vista)
        assert not llego
        esperado = _orden_del_contrato(vista)
        assert paradas == esperado, "faltó o sobró alguna parada"
        acciones = [b for b in vista.findChildren(QPushButton)
                    if b.property("accion_fila")]
        assert paradas[-1] is acciones[-1]

    def test_el_anillo_se_ve_en_las_paradas(self, qtbot) -> None:  # noqa: ANN001
        """No basta con tener el foco: tiene que pintarse. Se comprueba en
        una fila y en el paginador, comparando el píxel del borde con y sin
        foco."""
        ventana = _ventana(qtbot, "memoria_paginada")
        vista = ventana.memory
        fila = vista.findChildren(_MemoryRow)[0]
        paginador = _paginador(vista)
        assert paginador is not None
        # El borde de la fila mide 2 px y el del botón 1: se muestrea la
        # primera línea de píxeles, que está dentro del borde en los dos.
        sin = {w: _pintado(w).pixel(w.width() // 2, 0) for w in (fila, paginador)}
        _desde_el_encabezado(vista)
        paradas, llego = _recorrer(vista)
        assert llego
        con_paginador = _pintado(paginador).pixel(paginador.width() // 2, 0)
        assert con_paginador != sin[paginador], "el paginador enfocado se pinta igual"
        fila.setFocus(Qt.FocusReason.TabFocusReason)
        _asentar()
        assert _pintado(fila).pixel(fila.width() // 2, 0) != sin[fila]

    def test_contraprueba_sin_destino_en_el_recorrido_se_detecta(self, qtbot) -> None:  # noqa: ANN001
        """CONTRAPRUEBA. Se saca el paginador del recorrido —sin sustituirlo
        por otro control con el mismo texto— y la comprobación tiene que
        decir que NO se llegó."""
        ventana = _ventana(qtbot, "memoria_paginada")
        vista = ventana.memory
        paginador = _paginador(vista)
        paginador.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        _desde_el_encabezado(vista)
        paradas, llego = _recorrer(vista)
        assert not llego
        assert paginador not in paradas


class TestActivarConTeclado:
    """Activar «Cargar más» por el teclado admitido pide EXACTAMENTE una
    página a la fachada, sin doble carga y sin revelar nada."""

    @staticmethod
    async def _montar(qtbot, fachada: PagedMemoryFacade):  # noqa: ANN001, ANN205
        vista = MemoryView()
        qtbot.addWidget(vista)
        vista.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        vista.resize(900, 600)
        vista.show()
        rastreador, reloj = Tracker(), FakeClock()
        controlador = MemoryController(
            fachada, vista, rastreador.spawn, monotonic=reloj, delay=fake_delay,
        )
        MemoryBinder(vista).attach(controlador)
        controlador.start()
        controlador.on_shown()
        for _ in range(14):
            await asyncio.sleep(0)
        _asentar(8)
        _activar(vista)
        return vista, controlador

    @pytest.mark.parametrize("tecla", [Qt.Key.Key_Space, Qt.Key.Key_Return,
                                       Qt.Key.Key_Enter],
                             ids=["espacio", "return", "enter"])
    async def test_una_tecla_una_pagina(self, qtbot, tecla) -> None:  # noqa: ANN001
        fachada = PagedMemoryFacade()
        vista, controlador = await self._montar(qtbot, fachada)
        assert fachada.page_calls == [None]                 # la primera página
        _desde_el_encabezado(vista)
        paradas, llego = _recorrer(vista)
        assert llego, "hay que LLEGAR con Tab, no saltar"
        QTest.keyClick(QApplication.focusWidget(), tecla)
        for _ in range(14):
            await asyncio.sleep(0)
        assert fachada.page_calls == [None, "m0049"], fachada.page_calls
        assert controlador.state is MemoryState.READY      # nada revelado
        assert vista._last.detalle is None                 # noqa: SLF001

    async def test_mientras_carga_una_segunda_tecla_no_pide_otra(self, qtbot) -> None:  # noqa: ANN001
        fachada = PagedMemoryFacade()
        fachada.page_gate = asyncio.Event()                # la página no llega aún
        vista, controlador = await self._montar(qtbot, fachada)
        _desde_el_encabezado(vista)
        _, llego = _recorrer(vista)
        assert llego
        QTest.keyClick(QApplication.focusWidget(), Qt.Key.Key_Space)
        for _ in range(6):
            await asyncio.sleep(0)
        _asentar()
        assert fachada.page_calls == [None, "m0049"]
        # El control conserva el foco mientras carga y dice que carga.
        boton = _paginador(vista)
        assert boton is not None and boton.text() == "Cargando…"
        assert QApplication.focusWidget() is boton
        QTest.keyClick(boton, Qt.Key.Key_Space)
        QTest.keyClick(boton, Qt.Key.Key_Return)
        for _ in range(6):
            await asyncio.sleep(0)
        assert fachada.page_calls == [None, "m0049"], "doble carga"
        fachada.page_gate.set()
        for _ in range(14):
            await asyncio.sleep(0)
        assert vista._last.paginacion.cargados == 100        # noqa: SLF001

    async def test_tras_un_fallo_de_pagina_el_teclado_vuelve_a_pedirla(self, qtbot) -> None:  # noqa: ANN001
        fachada = PagedMemoryFacade()
        fachada.fail_offset = 50
        vista, controlador = await self._montar(qtbot, fachada)
        _desde_el_encabezado(vista)
        _, llego = _recorrer(vista)
        assert llego
        QTest.keyClick(QApplication.focusWidget(), Qt.Key.Key_Space)
        for _ in range(14):
            await asyncio.sleep(0)
        _asentar()
        assert vista._last.paginacion.aviso                  # noqa: SLF001
        assert fachada.page_calls == [None, "m0049"]
        # Las filas cargadas siguen, y el producto deja el foco en el control
        # NUEVO (el viejo se retiró con el aviso): es su contrato tras un fallo.
        assert len(vista.findChildren(_MemoryRow)) == 50
        assert vista.focusWidget() is _paginador(vista)
        # El control retirado era el que tenía el foco de la aplicación; al
        # destruirse, bajo `offscreen` la ventana pierde la activación que el
        # sistema real conserva. Se vuelve a activar para modelar eso.
        _activar(vista)
        fachada.fail_offset = None
        _desde_el_encabezado(vista)
        _, llego = _recorrer(vista)
        assert llego
        QTest.keyClick(QApplication.focusWidget(), Qt.Key.Key_Return)
        for _ in range(14):
            await asyncio.sleep(0)
        assert fachada.page_calls == [None, "m0049", "m0049"]
        assert vista._last.paginacion.cargados == 100        # noqa: SLF001
