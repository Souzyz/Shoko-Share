"""Componentes reutilizables de «Brasa» 2. Consumen DTOs seguros; ninguno
descifra contenido sensible. Sin emojis: iconos propios (icons.make_icon).
Ninguna etiqueta pinta fondo (transparente por tema)."""

from __future__ import annotations

from PySide6.QtCore import QEvent, QSize, Qt
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from asuna.interfaces.desktop.icons import make_icon
from asuna.interfaces.desktop.widgets import metricas
from asuna.interfaces.desktop.widgets.texto import ElidedLine
from asuna.interfaces.presentation.dtos import ConfirmCardDTO, ReminderCardDTO

_ICON = "#A99FA8"
_CONFIRM = "#D9A441"


def label(text: str, name: str = "body", *, wrap: bool = True) -> QLabel:
    lbl = QLabel(text)
    lbl.setObjectName(name)
    lbl.setWordWrap(wrap)
    lbl.setTextFormat(Qt.TextFormat.PlainText)  # nunca HTML/Markdown ni enlaces
    return lbl


def icon_button(name: str, tooltip: str) -> QPushButton:
    """Acción de fila sin texto visible. El tooltip NO basta: un lector de
    pantalla anuncia el nombre accesible, y sin él la acción era muda."""
    button = QPushButton()
    button.setObjectName("iconGhost")
    button.setIcon(make_icon(name, _ICON, 18))
    button.setIconSize(QSize(18, 18))
    button.setFixedSize(36, 36)  # target más cómodo (icono 18)
    button.setToolTip(tooltip)
    button.setAccessibleName(tooltip)
    button.setCursor(Qt.CursorShape.PointingHandCursor)
    return button


class Card(QFrame):
    def __init__(self, name: str = "card", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName(name)
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(24, 20, 24, 20)
        self._layout.setSpacing(8)

    def body(self) -> QVBoxLayout:
        return self._layout

    def tramo(self) -> QVBoxLayout:
        """Contenedor de un TRAMO de filas (una página) dentro del cuerpo: un
        QWidget sin marco ni márgenes y con el mismo espaciado del cuerpo, de
        modo que la geometría es idéntica a tener las filas sueltas. Al
        anexar una página, la tarjeta re-lay-outea solo el tramo nuevo (los
        anteriores conservan su geometría) en vez de todas sus filas: medido
        en la auditoría pre-voz, la pasada de eventos pasa de crecer 80 → 296
        ms en ocho páginas a ~45 ms constantes."""
        contenedor = QWidget()
        lay = QVBoxLayout(contenedor)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(self._layout.spacing())
        self._layout.addWidget(contenedor)
        return lay

    def add_title(self, text: str) -> None:
        title = QLabel(text.upper())
        title.setObjectName("cardTitle")
        self._layout.addWidget(title)
        self._layout.addSpacing(4)


def sub_surface(text: str) -> QFrame:
    """Sub-superficie (la única línea con fondo propio dentro de una tarjeta):
    p. ej. la cita del contenido a guardar."""
    frame = QFrame()
    frame.setObjectName("quote")
    inner = QVBoxLayout(frame)
    inner.setContentsMargins(12, 10, 12, 10)
    inner.addWidget(label(text, "body"))
    return frame


def make_banner(text: str) -> QFrame:
    """Banner informativo sereno: superficie neutra + filete ember + brasa
    hueca. Sin borde ámbar (reservado a confirmaciones)."""
    frame = QFrame()
    frame.setObjectName("banner")
    row = QHBoxLayout(frame)
    row.setContentsMargins(16, 12, 16, 12)
    row.setSpacing(12)
    ring = QLabel()  # brasa hueca pintada (sin glifo)
    ring.setFixedSize(14, 14)
    ring.setStyleSheet(
        "border: 2px solid #E8956D; border-radius: 7px; background: transparent;"
    )
    row.addWidget(ring, 0, Qt.AlignmentFlag.AlignTop)
    text_label = label(text, "bannerText")
    row.addWidget(text_label, 1)
    return frame


class ProviderChip(QLabel):
    """Proveedor configurado + disponibilidad. SIEMPRE sereno: «sin conexión»
    es un estado de disponibilidad en el texto, jamás un color de alarma ni el
    nombre del proveedor."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("providerChip")
        self._full = ""
        self.setIndent(0)
        self.setMinimumWidth(0)
        self.setMaximumWidth(208)
        self.set_state("nube", "disponible")

    def set_state(self, proveedor: str, disponibilidad: str) -> None:
        etiquetas = {
            "disponible": "disponible",
            "sin_conexion": "sin conexión",
            "no_disponible": "no disponible",
            "desconocida": "—",
        }
        full = f"{proveedor.capitalize()} · {etiquetas.get(disponibilidad, '—')}"
        self._full = full
        self.setToolTip(full)
        self.setAccessibleName(full)  # disponibilidad completa, aunque se elida
        self._reelide()
        self.updateGeometry()

    def sizeHint(self) -> QSize:
        hint = super().sizeHint()
        m = self.contentsMargins()
        return QSize(min(208, self.fontMetrics().horizontalAdvance(self._full)
                         + m.left() + m.right() + 2 * self.margin()), hint.height())

    def minimumSizeHint(self) -> QSize:
        return QSize(0, self.sizeHint().height())

    def _reelide(self) -> None:
        ancho = max(0, self.contentsRect().width() - 2 * self.margin())
        shown = self.fontMetrics().elidedText(self._full, Qt.TextElideMode.ElideRight, ancho)
        if self.text() != shown:
            self.setText(shown)

    def resizeEvent(self, event) -> None:  # noqa: ANN001
        super().resizeEvent(event)
        self._reelide()

    def changeEvent(self, event) -> None:  # noqa: ANN001
        super().changeEvent(event)
        if hasattr(self, "_full") and event.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange):
            self._reelide()


class ReminderRow(QFrame):
    """Resumen de Hoy: hora, contenido y navegación; no ejecuta escrituras.
    Las operaciones versionadas viven en la superficie Recordatorios."""

    def __init__(self, dto: ReminderCardDTO, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFixedHeight(52)
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(12)

        cuando = label(dto.cuando, "meta", wrap=False)
        cuando.setFixedWidth(88)
        cuando.setAlignment(Qt.AlignmentFlag.AlignVCenter)
        row.addWidget(cuando)

        # Elipsis REAL por métricas de fuente en vez de recorte en seco. Sin
        # tooltip: jamás se repite contenido sensible.
        contenido = ElidedLine(dto.contenido, "body", allow_tooltip=False)
        row.addWidget(contenido, 1)

        if dto.atrasado:
            dot = QLabel()  # punto ámbar pintado (sin glifo)
            dot.setFixedSize(9, 9)
            dot.setStyleSheet(
                f"background-color: {_CONFIRM}; border-radius: 4px;"
            )
            dot.setToolTip("Entregado, sin atender")
            row.addWidget(dot)

        self.abrir = QPushButton("Ver recordatorios")
        self.abrir.setObjectName("ghost")
        self.abrir.setMinimumHeight(metricas.OBJETIVO_MINIMO)
        self.abrir.setCursor(Qt.CursorShape.PointingHandCursor)
        row.addWidget(self.abrir)


class ConfirmCard(Card):
    """Resumen de una propuesta en Hoy. Abre su sesión para revisarla allí;
    no duplica el controlador de confirmación ni ejecuta la referencia."""

    MAX_WIDTH = 640

    def __init__(self, dto: ConfirmCardDTO, parent: QWidget | None = None) -> None:
        super().__init__(name="confirmCard", parent=parent)
        self.setMaximumWidth(self.MAX_WIDTH)  # Fable: confirmaciones máx 640
        self.ref = dto.ref
        self.add_title("Confirmación")

        # Línea conversacional + cita en sub-superficie + nota de cifrado.
        lead, quote, note = _split_confirm_lines(dto.lineas)
        if lead:
            self.body().addWidget(label(lead, "body"))
        if quote:
            self.body().addWidget(sub_surface(quote))
        if note:
            self.body().addWidget(label(note, "meta"))

        if dto.reforzada:
            self.body().addWidget(
                label("Es un dato sensible: confírmalo dos veces.", "meta")
            )

        self.body().addSpacing(8)
        botones = QHBoxLayout()
        botones.setSpacing(8)
        self.revisar = QPushButton("Revisar en conversación")
        self.revisar.setObjectName("ghost")
        self.revisar.setCursor(Qt.CursorShape.PointingHandCursor)
        self.revisar.setMinimumHeight(metricas.OBJETIVO_MINIMO)
        botones.addWidget(self.revisar)
        botones.addStretch(1)
        self.body().addLayout(botones)
        self.body().setAlignment(Qt.AlignmentFlag.AlignTop)

    def apply_width(self, width: int) -> None:
        """Fija el ancho efectivo responsive (min(640, viewport−32)); da a la
        cita un ancho definido para que envuelva completa, sin recorte."""
        self.setFixedWidth(width)


def _split_confirm_lines(lines: tuple[str, ...]) -> tuple[str, str, str]:
    """Separa las líneas de la propuesta en (introducción, cita, nota). La cita
    es la línea entrecomillada («…»); antes va el lead, después la nota."""
    quote = ""
    quote_index = None
    for i, line in enumerate(lines):
        if line.strip().startswith("«"):
            quote = line
            quote_index = i
            break
    if quote_index is None:
        return (" ".join(lines), "", "")
    lead = " ".join(lines[:quote_index]).strip()
    note = " ".join(lines[quote_index + 1:]).strip()
    return (lead, quote, note)
