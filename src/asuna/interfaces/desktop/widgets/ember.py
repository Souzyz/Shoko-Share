"""EmberIndicator: la presencia de ASUNA como un punto de luz cálida que
respira. Estados sin palabras: serena, pensando, atención, sin conexión,
pausada. Respeta «Reducir movimiento» (la animación se detiene y el color del
estado queda fijo). Para las capturas se pinta estático.
"""

from __future__ import annotations

from PySide6.QtCore import Qt, QTimer, QSize
from PySide6.QtGui import QColor, QPainter, QRadialGradient
from PySide6.QtWidgets import QWidget

from asuna.interfaces.desktop import motion

_EMBER = QColor("#E8956D")
_CONFIRM = QColor("#D9A441")
_PAUSED = QColor("#8A7F86")


class EmberIndicator(QWidget):
    STATES = ("serena", "pensando", "atencion", "sin_conexion", "pausada")

    def __init__(self, diameter: int = 28, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._d = diameter
        self._state = "serena"
        self._phase = 0.0
        self.setFixedSize(QSize(diameter + 8, diameter + 8))
        self._reduce_motion = False
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        motion.changes().connect(self._refresh_motion)

    def _refresh_motion(self, _reduced: bool) -> None:
        self.set_state(self._state)

    def sizeHint(self) -> QSize:
        return QSize(self._d + 8, self._d + 8)

    def _motion_off(self) -> bool:
        return self._reduce_motion or motion.reduced_motion()

    def set_state(self, state: str) -> None:
        if state not in self.STATES:
            return
        self._state = state
        animated = state in ("serena", "pensando") and not self._motion_off()
        if animated:
            self._timer.start(60)
        else:
            self._timer.stop()
        self.update()

    def set_reduce_motion(self, reduce: bool) -> None:
        self._reduce_motion = reduce
        self.set_state(self._state)

    def _tick(self) -> None:
        step = 0.06 if self._state == "serena" else 0.16
        self._phase = (self._phase + step) % 6.283
        self.update()

    def _core_color(self) -> QColor:
        if self._state == "atencion":
            return _CONFIRM
        if self._state == "pausada":
            return _PAUSED
        return _EMBER

    def paintEvent(self, event) -> None:  # noqa: ANN001
        import math

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        cx, cy = self.width() / 2, self.height() / 2
        color = self._core_color()

        # Respiración: escala suave del núcleo (0 en estados quietos).
        breathe = 0.0
        if self._state in ("serena", "pensando") and not self._motion_off():
            breathe = (math.sin(self._phase) + 1) / 2
        radius = self._d / 2 * (0.82 + 0.14 * breathe)

        if self._state == "sin_conexion":
            # Contorno hueco, quieta.
            pen = painter.pen()
            pen.setColor(color)
            pen.setWidth(2)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawEllipse(
                int(cx - radius), int(cy - radius),
                int(radius * 2), int(radius * 2),
            )
            painter.end()
            return

        # Halo cálido.
        glow = QRadialGradient(cx, cy, self._d / 2 + 4)
        halo = QColor(color)
        halo.setAlpha(150 if self._state == "atencion" else 90)
        glow.setColorAt(0.0, halo)
        transparent = QColor(color)
        transparent.setAlpha(0)
        glow.setColorAt(1.0, transparent)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(glow)
        painter.drawEllipse(0, 0, self.width(), self.height())

        # Núcleo.
        painter.setBrush(color)
        painter.drawEllipse(
            int(cx - radius), int(cy - radius),
            int(radius * 2), int(radius * 2),
        )
        painter.end()
