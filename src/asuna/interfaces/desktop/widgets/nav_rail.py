"""Riel de navegación primaria, adaptable. Ancho completo 232 px (icono +
etiqueta); colapsado 64 px (solo icono, con tooltip). La brasa y el chip de
proveedor viven al pie. Iconos propios (sin emojis)."""

from __future__ import annotations

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from asuna.interfaces.desktop.icons import make_icon
from asuna.interfaces.desktop.widgets.cards import ProviderChip
from asuna.interfaces.desktop.widgets.ember import EmberIndicator

# (clave, nombre de icono, etiqueta)
AREAS = (
    ("hoy", "hoy", "Hoy"),
    ("conversacion", "conversacion", "Conversación"),
    ("recordatorios", "recordatorios", "Recordatorios"),
    ("memoria", "memoria", "Memoria"),
)
ESTADO = ("estado", "estado", "Estado")

_SECONDARY = "#A99FA8"
_EMBER = "#E8956D"


def _conservar_hueco(widget: QWidget, conservar: bool) -> None:
    """Que ocultar el widget NO devuelva su alto al muelle. Sin esto, retirar
    la brasa y el chip subía todo lo de abajo y «Estado» —un destino de
    navegación— cambiaba de sitio al entrar y salir de Conversación."""
    politica = widget.sizePolicy()
    politica.setRetainSizeWhenHidden(conservar)
    widget.setSizePolicy(politica)


class NavRail(QFrame):
    area_selected = Signal(str)

    FULL_WIDTH = 232
    COLLAPSED_WIDTH = 64

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("navRail")
        self._collapsed = False
        self._senales = True
        self._buttons: dict[str, QPushButton] = {}
        self._icon_names: dict[str, str] = {}
        self._labels: dict[str, str] = {}
        self._active = "hoy"

        outer = QVBoxLayout(self)
        outer.setContentsMargins(12, 16, 12, 16)
        outer.setSpacing(4)

        for key, icon, text in AREAS:
            outer.addWidget(self._make_button(key, icon, text))
        outer.addStretch(1)
        outer.addWidget(self._make_button(*ESTADO))

        outer.addSpacing(12)
        self.ember = EmberIndicator(diameter=26)
        # La brasa solo la oculta Conversación, nunca el plegado: su hueco se
        # conserva siempre que esté oculta.
        _conservar_hueco(self.ember, True)
        ember_row = QHBoxLayout()
        ember_row.setContentsMargins(2, 0, 0, 0)
        ember_row.addWidget(self.ember)
        ember_row.addStretch(1)
        outer.addLayout(ember_row)
        outer.addSpacing(8)
        self.chip = ProviderChip()
        outer.addWidget(self.chip)

        self.set_active("hoy")
        self.setFixedWidth(self.FULL_WIDTH)

    def _make_button(self, key: str, icon: str, text: str) -> QPushButton:
        button = QPushButton(f"   {text}")
        button.setAccessibleName(text)
        button.setObjectName("navButton")
        button.setIcon(make_icon(icon, _SECONDARY, 20))
        button.setIconSize(QSize(20, 20))
        button.setMinimumHeight(40)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.clicked.connect(lambda: self.area_selected.emit(key))
        self._buttons[key] = button
        self._icon_names[key] = icon
        self._labels[key] = text
        return button

    def set_active(self, key: str) -> None:
        self._active = key
        for name, button in self._buttons.items():
            active = name == key
            button.setProperty("active", "true" if active else "false")
            button.setIcon(make_icon(
                self._icon_names[name], _EMBER if active else _SECONDARY, 20
            ))
            button.style().unpolish(button)
            button.style().polish(button)

    def set_senales_visibles(self, visibles: bool) -> None:
        """UI-2: mientras Conversación está activa, su cabecera muestra la
        brasa y el proveedor, y el riel deja de repetirlos. En el resto de
        superficies el riel se comporta como siempre. La regla de plegado
        sigue mandando sobre el chip."""
        if visibles == self._senales:
            return
        self._senales = visibles
        self.ember.setVisible(visibles)
        # El chip ocupa sitio siempre que el riel esté desplegado, se vea o
        # no; plegado no ocupa ninguno, como siempre.
        _conservar_hueco(self.chip, not self._collapsed)
        self.chip.setVisible(visibles and not self._collapsed)

    def set_collapsed(self, collapsed: bool) -> None:
        if collapsed == self._collapsed:
            return
        self._collapsed = collapsed
        for key, button in self._buttons.items():
            if collapsed:
                button.setText("")
                button.setToolTip(self._labels[key])
            else:
                button.setText(f"   {self._labels[key]}")
                button.setToolTip("")
        # El plegado y la cabecera de Conversación mandan LOS DOS sobre el
        # chip: se ve solo si el riel está expandido y la cabecera no lo está
        # mostrando ya. Plegado no reserva hueco: es la conducta de siempre.
        _conservar_hueco(self.chip, not collapsed)
        self.chip.setVisible(self._senales and not collapsed)
        self.setFixedWidth(
            self.COLLAPSED_WIDTH if collapsed else self.FULL_WIDTH
        )
