"""Gate de clave maestra: pantalla completa cuando falta la clave. Cálido
arriba, técnico en un bloque secundario (variables solo ahí, en monoespaciada).
No abre la Database ni carga datos detrás; nunca pide pegar la clave en la app.
"""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QFrame,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from asuna.identidad import NOMBRE_PERSONAJE
from asuna.interfaces.desktop.widgets.ember import EmberIndicator

_WARM_MISSING = (
    "Tus recuerdos están cifrados y a salvo. Necesito tu clave maestra para "
    "abrirlos."
)
_WARM_INVALID = (
    "La clave que encontré no abre tus recuerdos. Revisa que sea la correcta; "
    "su valor no se muestra."
)
# Indicación técnica del Gate: los nombres de las variables son croma TÉCNICO
# (`ASUNA_*`, permanentes). La frase final queda neutra para que la única
# superficie que necesariamente muestra un identificador técnico no mezcle
# el nombre técnico con el del personaje.
_TECH = (
    "Coloca la clave en la variable de entorno  ASUNA_MASTER_KEY  o en el "
    "archivo privado que indique  ASUNA_MASTER_KEY_FILE .\n"
    "La clave nunca se genera ni se escribe sola."
)


class GateView(QWidget):
    retry_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("gate")
        root = QVBoxLayout(self)
        root.setAlignment(Qt.AlignmentFlag.AlignCenter)
        root.setSpacing(18)

        self.ember = EmberIndicator(diameter=56)
        self.ember.set_state("sin_conexion")  # apagada / hueca
        root.addWidget(self.ember, 0, Qt.AlignmentFlag.AlignHCenter)
        root.addSpacing(6)

        titulo = QLabel(f"{NOMBRE_PERSONAJE} está protegida.")
        titulo.setObjectName("gateTitle")
        titulo.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        root.addWidget(titulo)

        self._warm = QLabel(_WARM_MISSING)
        self._warm.setObjectName("gateWarm")
        self._warm.setWordWrap(True)
        self._warm.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        self._warm.setFixedWidth(540)
        root.addWidget(self._warm, 0, Qt.AlignmentFlag.AlignHCenter)

        # Bloque técnico secundario: variables SOLO aquí, en monoespaciada.
        tech = QFrame()
        tech.setObjectName("gateTech")
        tech.setFixedWidth(560)
        tech_l = QVBoxLayout(tech)
        tech_l.setContentsMargins(18, 14, 18, 14)
        tech_label = QLabel(_TECH)
        tech_label.setObjectName("gateTech")
        tech_label.setWordWrap(True)
        tech_l.addWidget(tech_label)
        root.addWidget(tech, 0, Qt.AlignmentFlag.AlignHCenter)

        root.addSpacing(4)
        self._retry = QPushButton("Reintentar")
        self._retry.setObjectName("primary")
        self._retry.clicked.connect(self.retry_requested.emit)
        root.addWidget(self._retry, 0, Qt.AlignmentFlag.AlignHCenter)

        hint = QLabel("Cuando la clave esté en su lugar, vuelve a intentarlo.")
        hint.setObjectName("gateHint")
        hint.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        root.addWidget(hint, 0, Qt.AlignmentFlag.AlignHCenter)

    def set_reason(self, reason: str) -> None:
        self._warm.setText(
            _WARM_INVALID if reason == "key_invalid" else _WARM_MISSING
        )

    def set_retry_enabled(self, enabled: bool) -> None:
        self._retry.setEnabled(enabled)
