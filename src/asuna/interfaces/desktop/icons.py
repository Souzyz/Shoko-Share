"""Sistema de iconos propio de «Brasa» (sin emojis, sin descargas, sin nueva
dependencia). Cada icono se dibuja con QPainterPath dentro de una caja 20×20,
trazo 1.6, extremos y uniones redondeados, geometría coherente. `make_icon`
devuelve un QIcon monocromo del color pedido.
"""

from __future__ import annotations

import math
from functools import lru_cache

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import (
    QColor,
    QIcon,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
)

BOX = 20.0
STROKE = 1.6

_SECONDARY = "#A99FA8"
_EMBER = "#E8956D"
_CONFIRM = "#D9A441"
_SHIELD = "#9C8AC9"


def _pen(color: QColor) -> QPen:
    pen = QPen(color)
    pen.setWidthF(STROKE)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    return pen


def _draw(name: str, painter: QPainter) -> None:
    """Dibuja `name` en una caja 20×20 con el pen ya configurado."""
    if name == "hoy":
        painter.drawEllipse(QPointF(10, 10), 4.2, 4.2)
        for k in range(8):
            ang = k * math.pi / 4
            inner = 6.4
            outer = 8.6
            painter.drawLine(
                QPointF(10 + inner * math.cos(ang), 10 + inner * math.sin(ang)),
                QPointF(10 + outer * math.cos(ang), 10 + outer * math.sin(ang)),
            )
    elif name == "conversacion":
        path = QPainterPath()
        path.addRoundedRect(QRectF(3, 3.5, 14, 10), 4.5, 4.5)
        painter.drawPath(path)
        painter.drawPolyline(
            [QPointF(7.5, 13.2), QPointF(6.5, 16.5), QPointF(10.5, 13.2)]
        )
    elif name == "recordatorios":
        path = QPainterPath()
        path.moveTo(5.5, 14)
        path.lineTo(6.4, 8.2)
        path.cubicTo(6.9, 5.2, 13.1, 5.2, 13.6, 8.2)
        path.lineTo(14.5, 14)
        path.closeSubpath()
        painter.drawPath(path)
        painter.drawLine(QPointF(4.4, 14), QPointF(15.6, 14))
        painter.drawArc(QRectF(8.4, 14.4, 3.2, 3.0), 0, -180 * 16)
    elif name == "memoria":
        # Marcador/sello (recuerdo guardado): NO cerebro.
        path = QPainterPath()
        path.moveTo(6, 4)
        path.lineTo(14, 4)
        path.lineTo(14, 16)
        path.lineTo(10, 12.5)
        path.lineTo(6, 16)
        path.closeSubpath()
        painter.drawPath(path)
    elif name == "estado":
        for y in (6.5, 10, 13.5):
            painter.drawLine(QPointF(4, y), QPointF(16, y))
        painter.setBrush(painter.pen().color())
        painter.drawEllipse(QPointF(7.0, 6.5), 1.8, 1.8)
        painter.drawEllipse(QPointF(13.0, 10.0), 1.8, 1.8)
        painter.drawEllipse(QPointF(8.5, 13.5), 1.8, 1.8)
        painter.setBrush(Qt.BrushStyle.NoBrush)
    elif name == "completar":
        painter.drawPolyline(
            [QPointF(5, 10.5), QPointF(8.6, 14), QPointF(15, 6.5)]
        )
    elif name == "posponer":
        painter.drawEllipse(QPointF(10, 11), 5.6, 5.6)
        painter.drawLine(QPointF(10, 11), QPointF(10, 7.6))
        painter.drawLine(QPointF(10, 11), QPointF(12.6, 11))
        painter.drawArc(QRectF(4, 3.2, 6, 6), 20 * 16, 140 * 16)
    elif name == "editar":
        painter.drawLine(QPointF(5, 15), QPointF(13.5, 6.5))
        painter.drawLine(QPointF(13.5, 6.5), QPointF(15, 8))
        painter.drawLine(QPointF(15, 8), QPointF(6.5, 16.5))
        painter.drawLine(QPointF(5, 15), QPointF(4.6, 16.9))
    elif name == "cancelar":
        painter.drawLine(QPointF(6, 6), QPointF(14, 14))
        painter.drawLine(QPointF(14, 6), QPointF(6, 14))
    elif name == "anadir":
        painter.drawLine(QPointF(10, 4.5), QPointF(10, 15.5))
        painter.drawLine(QPointF(4.5, 10), QPointF(15.5, 10))
    elif name == "protegido":
        path = QPainterPath()
        path.moveTo(10, 3.5)
        path.lineTo(15.5, 6)
        path.lineTo(15.5, 10.5)
        path.cubicTo(15.5, 14, 12.8, 16, 10, 17)
        path.cubicTo(7.2, 16, 4.5, 14, 4.5, 10.5)
        path.lineTo(4.5, 6)
        path.closeSubpath()
        painter.drawPath(path)


def make_icon(name: str, color: str = _SECONDARY, size: int = 20) -> QIcon:
    """Icono vectorial rasterizado UNA vez por (nombre, color, tamaño). Cada
    fila de Recordatorios pide cuatro iconos: sin caché, una página de 50
    filas rasterizaba 200 pixmaps en cada render (auditoría pre-voz). QIcon
    es de copia implícita: devolver el mismo objeto es seguro y los píxeles
    son idénticos."""
    return _icono_cacheado(name, color, size)


@lru_cache(maxsize=256)
def _icono_cacheado(name: str, color: str, size: int) -> QIcon:
    scale = size / BOX
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.scale(scale, scale)
    painter.setPen(_pen(QColor(color)))
    _draw(name, painter)
    painter.end()
    return QIcon(pixmap)
