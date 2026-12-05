"""Widgets de TEXTO compartidos por las superficies Desktop.

Viven aparte porque los usan Recordatorios, Memoria y las tarjetas de Hoy: que
`widgets/cards.py` tuviera que importar desde `views/reminders.py` era una
inversion de capas que solo se sostenia por inercia.

Los dos resuelven el mismo problema —texto que no cabe— sin recortar en seco:
elipsis REAL calculada con metricas de fuente, nunca por conteo de caracteres.
Ninguno repite contenido sensible en un tooltip salvo que se pida
explicitamente para un dato no sensible (la recurrencia).
"""

from __future__ import annotations

from PySide6.QtCore import QPointF, QSize, Qt
from PySide6.QtGui import (
    QFontMetrics,
    QPainter,
    QPalette,
    QTextLayout,
    QTextOption,
)
from PySide6.QtWidgets import QLabel, QSizePolicy, QWidget


def plain(text: str, name: str = "body", *, wrap: bool = True) -> QLabel:
    """Etiqueta PlainText: nunca HTML/Markdown ni enlaces."""
    lbl = QLabel(text)
    lbl.setObjectName(name)
    lbl.setWordWrap(wrap)
    lbl.setTextFormat(Qt.TextFormat.PlainText)
    return lbl


class TwoLineElided(QWidget):
    """Contenido de fila a MÁXIMO dos líneas: word-wrap y elipsis REAL al final de
    la segunda línea vía `QTextLayout` (jamás corte por conteo de caracteres).
    PlainText; sin tooltip (nunca repite contenido sensible)."""

    _MAX_LINES = 2

    def __init__(self, text: str = "", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._text = text
        self.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
        )

    def setText(self, text: str) -> None:
        self._text = text
        self.updateGeometry()
        self.update()

    def text(self) -> str:
        return self._text

    def clear(self) -> None:  # para la purga
        self._text = ""
        self.update()

    def _line_height(self) -> int:
        return QFontMetrics(self.font()).lineSpacing()

    def sizeHint(self) -> QSize:
        return QSize(0, self._line_height() * self._MAX_LINES + 2)

    def minimumSizeHint(self) -> QSize:
        return QSize(0, self._line_height() * self._MAX_LINES + 2)

    def paintEvent(self, event) -> None:  # noqa: ANN001
        painter = QPainter(self)
        painter.setPen(self.palette().color(QPalette.ColorRole.WindowText))
        painter.setFont(self.font())
        fm = QFontMetrics(self.font())
        width = self.width()
        layout = QTextLayout(self._text, self.font(), painter.device())
        opt = QTextOption()
        opt.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        layout.setTextOption(opt)
        layout.beginLayout()
        y = 0.0
        spacing = fm.lineSpacing()
        drawn = 0
        while drawn < self._MAX_LINES:
            line = layout.createLine()
            if not line.isValid():
                break
            line.setLineWidth(width)
            if drawn == self._MAX_LINES - 1:
                start = line.textStart()
                length = line.textLength()
                if start + length < len(self._text):
                    # Queda texto tras la 2ª línea: elipsis REAL al final.
                    remaining = self._text[start:]
                    elided = fm.elidedText(
                        remaining, Qt.TextElideMode.ElideRight, width
                    )
                    painter.drawText(QPointF(0, y + fm.ascent()), elided)
                    drawn += 1
                    break
            line.draw(painter, QPointF(0, y))
            y += spacing
            drawn += 1
        layout.endLayout()


class ElidedLine(QLabel):
    """Una sola línea con `ElideRight`. `allow_tooltip=True` muestra el texto
    completo en un tooltip SOLO cuando queda truncado (para datos NO sensibles
    como la recurrencia); el contenido sensible usa `allow_tooltip=False`."""

    def __init__(
        self, text: str = "", name: str = "meta", *, allow_tooltip: bool = False
    ) -> None:
        super().__init__()
        self.setObjectName(name)
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setWordWrap(False)
        # Política horizontal IGNORADA: sin esto, una etiqueta de una línea
        # exige como mínimo el ancho de TODO su texto, y una fila con contenido
        # largo obligaba a scroll horizontal en vez de elidir. Ahora acepta el
        # ancho que le den y elide dentro de él.
        self.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
        )
        self.setMinimumWidth(0)
        self._full = text
        self._allow_tooltip = allow_tooltip
        self._relayout()

    def setFullText(self, text: str) -> None:
        self._full = text
        self._relayout()

    def full_text(self) -> str:
        return self._full

    def clear(self) -> None:  # para la purga
        self._full = ""
        super().clear()
        self.setToolTip("")

    def resizeEvent(self, event) -> None:  # noqa: ANN001
        self._relayout()
        super().resizeEvent(event)

    def _relayout(self) -> None:
        width = self.width() or self.sizeHint().width()
        elided = self.fontMetrics().elidedText(
            self._full, Qt.TextElideMode.ElideRight, max(1, width)
        )
        super().setText(elided)
        truncated = elided != self._full
        self.setToolTip(self._full if (self._allow_tooltip and truncated) else "")
