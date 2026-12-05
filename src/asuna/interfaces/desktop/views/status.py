"""Vista Qt de la superficie Estado (C9, Brasa 2.1 «Serenidad»).

Totalmente data-driven con ESTRUCTURA PERSISTENTE: título, banner, las cuatro
tarjetas, botón, pie, toggle y las cinco filas técnicas se construyen UNA sola
vez; `render` solo actualiza textos, visibilidad, propiedades, accesibles y
puntos ámbar. Jamás se reconstruye la columna ni se roba el foco: actualizar,
abrir «Detalles técnicos» o una recarga reactiva conservan la posición del
teclado (contrato de tarjetas estáticas de la Rev 2).

Una sola intención (`actualizar_requested`); cero sondas/toasts/escrituras.
Las cifras de gasto SOLO viven dentro del plegable y solo mientras está
abierto; `purge()` borra cifras, textos dinámicos y accesibles, conservando
únicamente estructura y copy fija segura. Durante «Actualizando…» el botón
queda DESHABILITADO DE VERDAD (honestidad accesible: Qt y los lectores lo
perciben como no disponible); si tenía el foco, la intención se registra, el
foco pasa a un ancla transitoria estable (el título «Estado») y al terminar
SOLO regresa al botón si sigue en esa ancla — una elección del usuario durante el
transitorio (tarjeta, toggle, otro control) o una ventana sin foco jamás se
roban. Las tarjetas se atenúan con opacidad (sin tocar foco ni enabled).
Sin componentes visuales nuevos; sin porcentajes, barras, spinners ni
verde-semáforo.
"""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QGridLayout,
    QGraphicsOpacityEffect,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from asuna.interfaces.desktop.controllers.status import StatusSnapshot
from asuna.interfaces.desktop.widgets import metricas
from asuna.interfaces.desktop.widgets.cards import label, make_banner
from asuna.interfaces.desktop.widgets.composicion import aplicar_metricas

COLUMN_MAX = metricas.COLUMNA_MAX
_AMBER = "#D9A441"          # token confirm existente (punto de atención C7)
_BOTON_ACTUALIZAR = "Actualizar estado"
_BOTON_ACTUALIZANDO = "Actualizando…"
_DETALLES_CERRADO = "▸ Detalles técnicos"
_DETALLES_ABIERTO = "▾ Detalles técnicos"
_TITULOS_HUMANOS = {
    "CONVERSACIÓN": "Conversación",
    "RECORDATORIOS Y AVISOS": "Recordatorios y avisos",
    "MEMORIA": "Memoria",
    "CUIDADO DEL GASTO": "Cuidado del gasto",
}
_TITULOS_CARDS = tuple(_TITULOS_HUMANOS)
_LINEAS_TECNICAS = (
    "Conversación", "Gasto de hoy", "Gasto del mes", "Zona horaria",
    "Actualizado",
)
_MAX_METAS = 3  # vigilancia meta + frase de avisos + meta de avisos


def _dot_ambar() -> QLabel:
    """Punto ámbar de 8 px (el de C7): señal de atención que SIEMPRE acompaña
    a texto; jamás la única señal."""
    dot = QLabel()
    dot.setFixedSize(8, 8)
    dot.setStyleSheet(
        f"background-color: {_AMBER}; border-radius: 4px;"
    )
    return dot


class _CardWidgets:
    """Referencias persistentes de una tarjeta (identidad estable)."""

    def __init__(self, outer, dot, frase, metas) -> None:  # noqa: ANN001
        self.outer = outer
        self.dot = dot
        self.frase = frase
        self.metas = metas


class StatusView(QWidget):
    actualizar_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._last: StatusSnapshot | None = None
        self._detalles_abiertos = False  # estado LOCAL: sobrevive renders
        # Intención de foco del botón: se registra al deshabilitarlo con foco,
        # el foco pasa a un ANCLA transitoria segura (el título «Estado») y
        # solo se restaura al botón si el foco SIGUE en esa ancla al terminar
        # (una elección del usuario durante el transitorio jamás se roba).
        self._foco_boton_pendiente = False
        self._ancla_foco: QWidget | None = None

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        body = QWidget()
        row = QHBoxLayout(body)
        row.setContentsMargins(48, 0, 48, 0)
        row.addStretch(1)
        column = QWidget()
        column.setMaximumWidth(COLUMN_MAX)
        self._col = QVBoxLayout(column)
        self._col.setContentsMargins(0, 56, 0, 24)
        self._col.setSpacing(14)
        row.addWidget(column, 20)
        row.addStretch(1)
        self._scroll.setWidget(body)
        outer.addWidget(self._scroll)
        self._outer_row = row
        # Pie FIJO fuera del scroll: el botón «Actualizar estado» y el
        # plegable viven aquí. Dentro del flujo, según el contenido (banner,
        # metas), el botón podía quedar cortado por el pliegue a 900×600 y
        # NINGUNA compactación uniforme resuelve todos los casos: arreglar el
        # parcial empujaba otros dos escenarios al corte. Fuera del scroll, la
        # única acción de la superficie queda SIEMPRE entera y alcanzable, en
        # cualquier resolución y escala.
        pie_fijo = QWidget()
        pie_row = QHBoxLayout(pie_fijo)
        pie_row.setContentsMargins(48, 0, 48, 0)
        pie_row.addStretch(1)
        pie_columna = QWidget()
        pie_columna.setMaximumWidth(COLUMN_MAX)
        self._pie_col = QVBoxLayout(pie_columna)
        self._pie_col.setContentsMargins(0, 8, 0, 24)
        self._pie_col.setSpacing(8)
        pie_row.addWidget(pie_columna, 20)
        pie_row.addStretch(1)
        outer.addWidget(pie_fijo)
        self._pie_row = pie_row
        self._build_estructura()
        self._aplicar_metricas()

    def _ancho_ventana(self) -> int:
        window = self.window()
        return window.width() if window is not None else self.width()

    def _aplicar_metricas(self) -> None:
        """Ritmo del rango vigente. A 900×600 las cuatro tarjetas se compactan
        (relleno y separación menores) sin perder la estructura estable."""
        ancho = self._ancho_ventana()
        aplicar_metricas(
            ancho, fila_exterior=self._outer_row, columna_layout=self._col
        )
        horizontal, vertical = metricas.relleno_tarjeta(ancho)
        for card in self._cards:
            interior = card.outer.findChild(QFrame, "card")
            if interior is not None and interior.layout() is not None:
                interior.layout().setContentsMargins(
                    horizontal, vertical, horizontal, vertical
                )
        self._tarjetas_col.setSpacing(metricas.espacio_columna(ancho))
        # El pie fijo comparte los márgenes laterales de la columna.
        lateral = metricas.margen_lateral(ancho)
        self._pie_row.setContentsMargins(lateral, 0, lateral, 0)
        self._pie_col.setContentsMargins(
            0, 8, 0, metricas.margen_inferior(ancho)
        )

    def resizeEvent(self, event) -> None:  # noqa: ANN001
        self._aplicar_metricas()
        super().resizeEvent(event)

    # ------------------------------------------------------------------
    # Estructura persistente (se construye EXACTAMENTE una vez)
    # ------------------------------------------------------------------

    def _build_estructura(self) -> None:
        # Encabezado + resumen.
        self._titulo = QLabel("Estado")
        self._titulo.setObjectName("display")
        self._titulo.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self._titulo.setAccessibleName("Estado")
        self._col.addWidget(self._titulo)
        self._contexto = label("", "contextLine")
        self._col.addWidget(self._contexto)
        self._col.addSpacing(8)

        # Banner persistente (máximo UNO; oculto sin situación).
        self._banner = make_banner("")
        self._banner_text = self._banner.findChild(QLabel, "bannerText")
        self._banner.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self._banner.setVisible(False)
        self._col.addWidget(self._banner)

        # Cuatro tarjetas persistentes (identidad estable entre renders).
        self._tarjetas_holder = QWidget()
        tarjetas_col = QVBoxLayout(self._tarjetas_holder)
        tarjetas_col.setContentsMargins(0, 0, 0, 0)
        tarjetas_col.setSpacing(14)
        self._tarjetas_col = tarjetas_col
        self._cards: list[_CardWidgets] = []
        for titulo in _TITULOS_CARDS:
            card = self._build_card(titulo)
            self._cards.append(card)
            tarjetas_col.addWidget(card.outer)
        self._col.addWidget(self._tarjetas_holder)

        # Zona de actualización: ÚNICO botón + pie temporal.
        zona = QWidget()
        zrow = QHBoxLayout(zona)
        zrow.setContentsMargins(0, 4, 0, 0)
        zrow.setSpacing(12)
        self._boton = QPushButton(_BOTON_ACTUALIZAR)
        self._boton.setObjectName("ghost")
        self._boton.setMinimumHeight(32)
        self._boton.setCursor(Qt.CursorShape.PointingHandCursor)
        self._boton.clicked.connect(self._emit_actualizar)
        zrow.addWidget(self._boton)
        self._pie = label("", "meta", wrap=False)
        self._pie.setVisible(False)
        zrow.addWidget(self._pie)
        zrow.addStretch(1)
        self._pie_col.addWidget(zona)

        # Plegable «Detalles técnicos» (toggle + bloque, persistentes).
        holder = QWidget()
        dcol = QVBoxLayout(holder)
        dcol.setContentsMargins(0, 0, 0, 0)
        dcol.setSpacing(8)
        self._toggle = QPushButton(_DETALLES_CERRADO)
        self._toggle.setObjectName("plain")
        self._toggle.setMinimumHeight(32)
        self._toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self._toggle.setAccessibleName("Detalles técnicos")
        self._toggle.clicked.connect(self._toggle_detalles)
        self._toggle.setVisible(False)
        trow = QHBoxLayout()
        trow.setContentsMargins(0, 0, 0, 0)
        trow.addWidget(self._toggle)
        trow.addStretch(1)
        dcol.addLayout(trow)
        self._detalles_frame = QFrame()
        self._detalles_frame.setObjectName("quote")
        grid = QGridLayout(self._detalles_frame)
        grid.setContentsMargins(16, 12, 16, 12)
        grid.setHorizontalSpacing(16)
        grid.setVerticalSpacing(4)
        self._tec_valores: list[QLabel] = []
        for fila, nombre in enumerate(_LINEAS_TECNICAS):
            etiqueta = label(nombre, "estadoTech", wrap=False)
            grid.addWidget(etiqueta, fila, 0, Qt.AlignmentFlag.AlignTop)
            valor = label("", "estadoTech")
            self._tec_valores.append(valor)
            grid.addWidget(valor, fila, 1)
        grid.setColumnStretch(1, 1)
        self._detalles_frame.setVisible(False)
        dcol.addWidget(self._detalles_frame)
        self._pie_col.addWidget(holder)
        self._col.addStretch(1)

    def _build_card(self, titulo: str) -> _CardWidgets:
        outer = QFrame()
        outer.setObjectName("estadoCardFocus")
        outer.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        outer.setAccessibleName(_TITULOS_HUMANOS[titulo])
        wrap = QVBoxLayout(outer)
        wrap.setContentsMargins(0, 0, 0, 0)
        frame = QFrame()
        frame.setObjectName("card")
        lay = QVBoxLayout(frame)
        lay.setContentsMargins(24, 20, 24, 20)
        lay.setSpacing(8)
        head = QHBoxLayout()
        head.setSpacing(8)
        dot = _dot_ambar()
        dot.setVisible(False)
        head.addWidget(dot, 0, Qt.AlignmentFlag.AlignVCenter)
        head.addWidget(label(titulo, "cardTitle", wrap=False))
        head.addStretch(1)
        lay.addLayout(head)
        frase = label("", "chatBody")
        lay.addWidget(frase)
        metas: list[QLabel] = []
        for _ in range(_MAX_METAS):
            meta = label("", "meta")
            meta.setVisible(False)
            metas.append(meta)
            lay.addWidget(meta)
        wrap.addWidget(frame)
        return _CardWidgets(outer, dot, frase, metas)

    # ------------------------------------------------------------------
    # Puerto de render / purga (SIN reconstrucción; foco intacto)
    # ------------------------------------------------------------------

    def purge(self) -> None:
        """Purga COMPLETA de lo dinámico: cifras (incluidas las cinco líneas
        técnicas), textos, accesibles y snapshot. Conserva únicamente la
        estructura y la copy fija segura (título, versalitas, etiquetas)."""
        self._last = None
        self._contexto.clear()
        self._contexto.setAccessibleName("")
        self._titulo.setAccessibleName("")
        self._banner_text.clear()
        self._banner.setAccessibleName("")
        self._banner.setVisible(False)
        for card in self._cards:
            card.frase.clear()
            card.dot.setVisible(False)
            card.outer.setAccessibleName("")
            card.outer.setAccessibleDescription("")
            for meta in card.metas:
                meta.clear()
                meta.setVisible(False)
        self._pie.clear()
        self._pie.setVisible(False)
        for valor in self._tec_valores:
            valor.clear()
        self._detalles_frame.setVisible(False)
        self._toggle.setVisible(False)
        self._toggle.setAccessibleName("")
        self._tarjetas_holder.setGraphicsEffect(None)
        self._boton.setText(_BOTON_ACTUALIZAR)
        self._boton.setEnabled(True)
        self._foco_boton_pendiente = False  # jamás robar foco tras una purga
        self._ancla_foco = None

    def render(self, snapshot: StatusSnapshot) -> None:
        self._last = snapshot
        # Accesibles fijos seguros (re-afirmados tras una purga).
        self._titulo.setAccessibleName("Estado")
        self._toggle.setAccessibleName("Detalles técnicos")
        self._contexto.setText(snapshot.contexto)
        self._contexto.setAccessibleName(snapshot.contexto)

        # Banner único: mostrar/ocultar SIN texto residual.
        if snapshot.banner:
            self._banner_text.setText(snapshot.banner)
            self._banner.setAccessibleName(snapshot.banner)
            self._banner.setVisible(True)
        else:
            self._banner_text.clear()
            self._banner.setAccessibleName("")
            self._banner.setVisible(False)

        # Tarjetas: las MISMAS cuatro instancias siempre (esqueleto incluido).
        if snapshot.cargando:
            for card in self._cards:
                card.dot.setVisible(False)
                card.frase.setText("")
                card.outer.setAccessibleName(
                    _TITULOS_HUMANOS[_TITULOS_CARDS[self._cards.index(card)]]
                )
                card.outer.setAccessibleDescription("")
                for meta in card.metas:
                    meta.clear()
                    meta.setVisible(False)
        else:
            for card, data in zip(self._cards, snapshot.tarjetas):
                card.dot.setVisible(data.punto_ambar)
                card.frase.setText(data.frase)
                card.outer.setAccessibleName(
                    _TITULOS_HUMANOS.get(data.titulo, data.titulo)
                )
                card.outer.setAccessibleDescription(
                    " ".join((data.frase, *data.metas))
                )
                for i, meta in enumerate(card.metas):
                    if i < len(data.metas):
                        meta.setText(data.metas[i])
                        meta.setVisible(True)
                    else:
                        meta.clear()
                        meta.setVisible(False)

        # Estado transitorio: atenuación por OPACIDAD de las tarjetas y botón
        # DESHABILITADO DE VERDAD (honestidad accesible: Qt y los lectores de
        # pantalla lo perciben como no disponible, decisión vinculante de
        # Fable). Si el botón tenía el foco, se REGISTRA la intención — Qt
        # mueve el foco a un objetivo válido mientras tanto — y se RESTAURA al
        # mismo botón persistente al terminar; un foco ajeno jamás se roba.
        if snapshot.actualizando:
            efecto = QGraphicsOpacityEffect(self._tarjetas_holder)
            efecto.setOpacity(0.6)
            self._tarjetas_holder.setGraphicsEffect(efecto)
        else:
            self._tarjetas_holder.setGraphicsEffect(None)
        self._boton.setText(
            _BOTON_ACTUALIZANDO if snapshot.actualizando
            else _BOTON_ACTUALIZAR
        )
        if snapshot.actualizando:
            if self._boton.hasFocus():
                # Intención de restauración + ancla transitoria ESTABLE (el
                # título «Estado»): el foco jamás queda sobre un widget
                # deshabilitado ni en un destino impredecible.
                self._foco_boton_pendiente = True
                self._ancla_foco = self._titulo
                self._titulo.setFocus()
            self._boton.setEnabled(False)
        else:
            self._boton.setEnabled(True)
            if self._foco_boton_pendiente:
                actual = QApplication.focusWidget()
                if self._ancla_foco is not None and actual is self._ancla_foco:
                    # Nadie movió el foco: regresa al mismo botón persistente.
                    self._boton.setFocus()
                # Si el usuario eligió una tarjeta/toggle/otro control, o la ventana
                # perdió el foco (focusWidget() is None): JAMÁS se roba.
                self._foco_boton_pendiente = False
                self._ancla_foco = None

        if snapshot.pie:
            self._pie.setText(snapshot.pie)
            self._pie.setVisible(True)
        else:
            self._pie.clear()
            self._pie.setVisible(False)

        self._sync_detalles()

    # ------------------------------------------------------------------
    # Internos
    # ------------------------------------------------------------------

    def _emit_actualizar(self) -> None:
        # Defensa en profundidad: la semántica principal es el estado enabled
        # REAL del botón (deshabilitado durante el transitorio).
        if self._last is not None and self._last.actualizando:
            return
        self.actualizar_requested.emit()

    def _sync_detalles(self) -> None:
        """Sincroniza el plegable SIN reconstruir. Las cifras solo se escriben
        cuando el bloque está abierto (cerrado ⇒ etiquetas de valor vacías)."""
        tiene = self._last is not None and self._last.detalles is not None
        self._toggle.setVisible(tiene)
        self._toggle.setText(
            _DETALLES_ABIERTO if self._detalles_abiertos
            else _DETALLES_CERRADO
        )
        abierto = tiene and self._detalles_abiertos
        if abierto:
            d = self._last.detalles
            valores = (
                d.conversacion, d.gasto_dia, d.gasto_mes, d.zona,
                d.actualizado,
            )
            for etiqueta, valor in zip(self._tec_valores, valores):
                etiqueta.setText(valor)
        else:
            for etiqueta in self._tec_valores:
                etiqueta.clear()
        self._detalles_frame.setVisible(abierto)

    def _toggle_detalles(self) -> None:
        self._detalles_abiertos = not self._detalles_abiertos
        self._sync_detalles()
