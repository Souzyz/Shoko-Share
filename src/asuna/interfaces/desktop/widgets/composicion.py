"""Utilidades de composición compartidas por las cinco superficies.

`limpiar` es la única forma autorizada de vaciar un layout en Desktop. Retirar
un widget del layout NO basta: sigue siendo hijo de su padre y Qt lo pinta
encima con su geometría vieja hasta que el bucle de eventos curse la
destrucción diferida. Ese descuido produjo widgets fantasma reales sobre el
calendario del selector; aquí queda resuelto en un solo sitio para que ninguna
superficie lo repita.
"""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import QPoint, QRect, QSize, Qt
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLayout,
    QLayoutItem,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from asuna.interfaces.desktop.widgets import metricas


def limpiar(layout: QLayout, scrub: Callable[[QWidget], None] | None = None) -> None:
    """Vacía el layout destruyendo su contenido.

    `scrub` se aplica ANTES de destruir (privacidad: borra textos y accesibles
    de forma sincrónica). Después se desliga del padre y se programa la
    destrucción: sin lo primero quedaría un huérfano visible.
    """
    while layout.count():
        item = layout.takeAt(0)
        widget = item.widget()
        if widget is not None:
            if scrub is not None:
                scrub(widget)
            widget.setParent(None)
            widget.deleteLater()
        elif item.layout() is not None:
            limpiar(item.layout(), scrub)


def a_la_izquierda(widget: QWidget) -> QWidget:
    """Envuelve un widget para que conserve su tamaño natural y se alinee al
    eje izquierdo de la columna, en vez de estirarse a todo el ancho."""
    holder = QWidget()
    fila = QHBoxLayout(holder)
    fila.setContentsMargins(0, 0, 0, 0)
    fila.addWidget(widget)
    fila.addStretch(1)
    return holder


def separador() -> QWidget:
    """Filete decorativo de Hoy/Recordatorios desde el token vigente."""
    from asuna.interfaces.desktop.theme import TOKENS

    line = QWidget()
    line.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
    line.setFixedHeight(1)
    line.setStyleSheet(f"background-color: {TOKENS['line']};")
    return line


def vaciar_conservando(layout: QLayout, conservados: set[QWidget]) -> None:
    """Vacía el layout destruyendo todo SALVO los widgets indicados, que solo
    se retiran para volver a colocarse.

    Lo necesitan las ruedas: repintan sus valores en cada cambio, pero los
    botones persistentes (±5 min) deben sobrevivir para conservar su foco.
    """
    while layout.count():
        item = layout.takeAt(0)
        widget = item.widget()
        if widget is None:
            continue
        widget.setParent(None)
        if widget not in conservados:
            widget.deleteLater()


def focos_en_orden(raiz: QWidget) -> list[QWidget]:
    """Widgets enfocables de `raiz` en ORDEN DE LAYOUT (no de creación).

    Es la diferencia entre un orden de tabulación deliberado y uno accidental:
    al reconstruir una sección, los widgets nuevos nacen después que los
    botones de acción y Qt los tabularía al final, detrás de «Cancelar».
    """
    encontrados: list[QWidget] = []

    def _recorrer(layout: QLayout) -> None:
        for indice in range(layout.count()):
            item = layout.itemAt(indice)
            hijo = item.widget()
            if hijo is not None:
                if hijo.focusPolicy() != Qt.FocusPolicy.NoFocus:
                    encontrados.append(hijo)
                if hijo.layout() is not None:
                    _recorrer(hijo.layout())
            elif item.layout() is not None:
                _recorrer(item.layout())

    if raiz.layout() is not None:
        _recorrer(raiz.layout())
    return encontrados


def encadenar_tabulacion(widgets: list[QWidget]) -> None:
    """Fija el orden de tabulación siguiendo la lista dada."""
    for anterior, siguiente in zip(widgets, widgets[1:]):
        QWidget.setTabOrder(anterior, siguiente)


def asegurar_visible(widget: QWidget) -> None:
    """Desplaza la región de scroll que contenga al widget hasta dejarlo a la
    vista. Se usa al plegar un bloque alto (el calendario): devolver el foco no
    sirve de nada si la acción queda fuera de la ventana."""
    padre = widget.parentWidget()
    while padre is not None:
        if isinstance(padre, QScrollArea):
            padre.ensureWidgetVisible(widget)
            return
        padre = padre.parentWidget()


def asegurar_visible_tras_asentar(widget: QWidget, intentos: int = 3) -> None:
    """`asegurar_visible` AHORA y de nuevo tras cada ciclo de eventos, hasta
    `intentos` veces. La geometría de filas recién anexadas dentro de un
    QScrollArea se asienta en DOS pasadas (los LayoutRequest suben en
    cascada y el área redimensiona su contenido en la segunda): un solo
    intento diferido desplazaría con medidas viejas. Tolerante a que el
    widget se destruya entre tanto."""
    from PySide6.QtCore import QTimer

    def paso(restantes: int) -> None:
        try:
            asegurar_visible(widget)
        except RuntimeError:
            return  # el widget ya no existe
        if restantes > 0:
            QTimer.singleShot(0, lambda: paso(restantes - 1))

    paso(intentos)


class FilaFluida(QLayout):
    """Fila que ENVUELVE de forma determinista cuando el ancho no alcanza.

    Cada elemento conserva su `sizeHint`: nunca se encoge un control para que
    quepa, así los objetivos táctiles siguen siendo objetivos táctiles. Es lo
    que permite que los accesos rápidos y «Elegir otra fecha» compartan fila a
    1920 y bajen a dos filas a 900 sin decisiones distintas por resolución.
    """

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        espacio_h: int = 6,
        espacio_v: int = 6,
    ) -> None:
        super().__init__(parent)
        self._items: list[QLayoutItem] = []
        self._espacio_h = espacio_h
        self._espacio_v = espacio_v
        self.setContentsMargins(0, 0, 0, 0)

    # -- contrato de QLayout ----------------------------------------------

    def addItem(self, item: QLayoutItem) -> None:  # noqa: N802
        self._items.append(item)

    def count(self) -> int:
        return len(self._items)

    def itemAt(self, index: int) -> QLayoutItem | None:  # noqa: N802
        if 0 <= index < len(self._items):
            return self._items[index]
        return None

    def takeAt(self, index: int) -> QLayoutItem | None:  # noqa: N802
        if 0 <= index < len(self._items):
            return self._items.pop(index)
        return None

    def expandingDirections(self) -> Qt.Orientations:  # noqa: N802
        return Qt.Orientations(Qt.Orientation(0))

    def hasHeightForWidth(self) -> bool:  # noqa: N802
        return True

    def heightForWidth(self, ancho: int) -> int:  # noqa: N802
        return self._colocar(QRect(0, 0, ancho, 0), probar=True)

    def setGeometry(self, rect: QRect) -> None:  # noqa: N802
        super().setGeometry(rect)
        self._colocar(rect, probar=False)

    def sizeHint(self) -> QSize:  # noqa: N802
        return self.minimumSize()

    def minimumSize(self) -> QSize:  # noqa: N802
        # El mínimo es el elemento MÁS ANCHO: así una fila fluida jamás obliga
        # a scroll horizontal, solo a envolver.
        tamano = QSize(0, 0)
        for item in self._items:
            tamano = tamano.expandedTo(item.minimumSize())
        margenes = self.contentsMargins()
        return tamano + QSize(
            margenes.left() + margenes.right(),
            margenes.top() + margenes.bottom(),
        )

    # -- colocación --------------------------------------------------------

    def _colocar(self, rect: QRect, *, probar: bool) -> int:
        margenes = self.contentsMargins()
        util = rect.adjusted(
            margenes.left(), margenes.top(), -margenes.right(), -margenes.bottom()
        )
        x = util.x()
        y = util.y()
        alto_fila = 0
        for item in self._items:
            hint = item.sizeHint()
            siguiente = x + hint.width()
            if alto_fila > 0 and siguiente > util.right() + 1:
                x = util.x()
                y += alto_fila + self._espacio_v
                alto_fila = 0
                siguiente = x + hint.width()
            if not probar:
                item.setGeometry(QRect(QPoint(x, y), hint))
            x = siguiente + self._espacio_h
            alto_fila = max(alto_fila, hint.height())
        return y + alto_fila - rect.y() + margenes.bottom()


def fila_fluida(
    widgets: list[QWidget], *, espacio_h: int = 6, espacio_v: int = 6
) -> QWidget:
    """Envuelve widgets en una `FilaFluida` lista para añadir a una columna."""
    holder = QWidget()
    holder.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
    layout = FilaFluida(holder, espacio_h=espacio_h, espacio_v=espacio_v)
    for widget in widgets:
        layout.addWidget(widget)
    return holder


def aplicar_metricas(
    ancho_ventana: int, *, fila_exterior: QLayout, columna_layout: QLayout
) -> None:
    """Aplica márgenes y ritmo del rango vigente a una superficie.

    Las cinco superficies comparten esta llamada, así que cambiar el ritmo a
    900×600 es una sola decisión y no cinco copias que se desincronizan.
    """
    lateral = metricas.margen_lateral(ancho_ventana)
    fila_exterior.setContentsMargins(lateral, 0, lateral, 0)
    columna_layout.setContentsMargins(
        0, metricas.margen_superior(ancho_ventana), 0,
        metricas.margen_inferior(ancho_ventana),
    )
    columna_layout.setSpacing(metricas.espacio_columna(ancho_ventana))
