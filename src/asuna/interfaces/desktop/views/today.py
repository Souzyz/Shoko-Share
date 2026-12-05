"""Vista «Hoy»: el vestíbulo. Datos SOLO deterministas (recordatorios,
confirmaciones pendientes, estado, saludo por hora local). Sin agenda externa
ni resumen inventado.

Composición: UNA región de scroll (como las otras cuatro superficies) y UN eje
—todo se alinea a la izquierda de la columna, incluido el bloque de presencia
del estado vacío—, para que la pantalla no se lea rota a 1920. Márgenes,
ancho de columna y ritmo salen de `widgets/metricas.py`: una sola fuente para
las cinco superficies.
"""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from asuna.interfaces.desktop.widgets import metricas
from asuna.interfaces.desktop.widgets.cards import (
    Card,
    ConfirmCard,
    ReminderRow,
    label,
    make_banner,
)
from asuna.interfaces.desktop.widgets.composicion import (
    a_la_izquierda,
    aplicar_metricas,
    limpiar,
    separador as _separator,
)
from asuna.interfaces.desktop.widgets.ember import EmberIndicator
from asuna.interfaces.presentation.dtos import TodayDTO
from asuna.routine.models import RoutineDay
from asuna.interfaces.desktop.views.routine import RoutineCard
from asuna.agenda.models import AgendaDay
from asuna.interfaces.desktop.views.agenda import AgendaCard

COLUMN_MAX = metricas.COLUMNA_MAX


class TodayView(QWidget):
    area_requested = Signal(str)
    confirmation_session_requested = Signal(str)
    routine_create_requested = Signal(str)
    routine_edit_requested = Signal(object)
    routine_finish_requested = Signal(object, bool)
    routine_preferences_requested = Signal()
    routine_day_requested = Signal(object)
    agenda_connect_requested = Signal()
    agenda_sync_requested = Signal()
    agenda_disconnect_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._confirm_card: QWidget | None = None
        self._routine: RoutineDay | None = None
        self._agenda: AgendaDay | None = None
        self._last_dto: TodayDTO | None = None
        self._last_banner: str | None = None
        self._routine_error: str | None = None
        self._agenda_error: str | None = None
        # Estado de la brasa (de la disponibilidad conocida por Desktop): se
        # CONSERVA para renders posteriores y se actualiza en vivo si el bloque de
        # presencia existe (eventos de disponibilidad posteriores al boot).
        self._ember_state = "serena"
        self._empty_ember: EmberIndicator | None = None

        marco = QVBoxLayout(self)
        marco.setContentsMargins(0, 0, 0, 0)
        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        body = QWidget()
        outer = QHBoxLayout(body)
        outer.setContentsMargins(48, 0, 48, 0)
        outer.addStretch(1)
        self._column = QWidget()
        self._column.setMaximumWidth(COLUMN_MAX)
        self._root = QVBoxLayout(self._column)
        self._root.setContentsMargins(0, 56, 0, 24)
        self._root.setSpacing(16)
        outer.addWidget(self._column, 20)
        outer.addStretch(1)
        self._outer = outer
        self._scroll.setWidget(body)
        marco.addWidget(self._scroll)
        self._aplicar_metricas()

    def _ancho_ventana(self) -> int:
        window = self.window()
        return window.width() if window is not None else self.width()

    def _column_width(self) -> int:
        return metricas.ancho_columna(self._ancho_ventana())

    def _confirm_width(self) -> int:
        return metricas.ancho_confirmacion(self._ancho_ventana())

    def _aplicar_metricas(self) -> None:
        aplicar_metricas(
            self._ancho_ventana(),
            fila_exterior=self._outer, columna_layout=self._root,
        )

    def resizeEvent(self, event) -> None:  # noqa: ANN001
        self._aplicar_metricas()
        card = self._confirm_card
        if card is not None:
            try:
                card.apply_width(self._confirm_width())
            except RuntimeError:
                self._confirm_card = None
        super().resizeEvent(event)

    def set_ember_state(self, state: str) -> None:
        """Actualiza la brasa de Hoy con la MISMA fuente de estado que el riel
        (la disponibilidad que conoce Desktop). Conserva el estado para renders
        posteriores y refresca en vivo el bloque de presencia si existe."""
        self._ember_state = state
        if self._empty_ember is not None:
            try:
                self._empty_ember.set_state(state)
            except RuntimeError:
                self._empty_ember = None  # el bloque ya se destruyó

    def render(
        self, dto: TodayDTO, banner: str | None = None, ember: str | None = None
    ) -> None:
        self._last_dto, self._last_banner = dto, banner
        # La brasa del bloque vacío usa el estado de disponibilidad REAL que ya
        # conoce la composición Desktop (no se deduce del banner ni se sondea).
        if ember is not None:
            self._ember_state = ember
        _clear(self._root)
        self._confirm_card = None
        self._empty_ember = None

        saludo = QLabel(dto.saludo)
        saludo.setObjectName("display")
        self._root.addWidget(saludo)
        self._root.addWidget(label(dto.linea_contexto, "contextLine"))
        self._root.addSpacing(16)

        for notice in dict.fromkeys((banner, self._routine_error, self._agenda_error)):
            if notice is not None:
                self._root.addWidget(make_banner(notice))
                self._root.addSpacing(8)

        if dto.confirmacion is not None:
            card = ConfirmCard(dto.confirmacion)
            session_id = dto.confirmacion.ref.session_id
            card.revisar.clicked.connect(
                lambda: self.confirmation_session_requested.emit(session_id)
            )
            card.apply_width(self._confirm_width())
            self._confirm_card = card
            self._root.addWidget(a_la_izquierda(card))

        if self._routine is not None:
            routine = RoutineCard(self._routine)
            routine.create_requested.connect(self.routine_create_requested)
            routine.edit_requested.connect(self.routine_edit_requested)
            routine.finish_requested.connect(self.routine_finish_requested)
            routine.preferences_requested.connect(self.routine_preferences_requested)
            routine.day_requested.connect(self.routine_day_requested)
            self._root.addWidget(routine)

        if self._agenda is not None:
            agenda = AgendaCard(self._agenda)
            agenda.connect_requested.connect(self.agenda_connect_requested)
            agenda.sync_requested.connect(self.agenda_sync_requested)
            agenda.disconnect_requested.connect(self.agenda_disconnect_requested)
            self._root.addWidget(agenda)

        if dto.proximos:
            card = Card()
            card.add_title("Próximos")
            for i, r in enumerate(dto.proximos):
                if i:
                    card.body().addWidget(_separator())
                fila = ReminderRow(r)
                fila.abrir.clicked.connect(lambda: self.area_requested.emit("recordatorios"))
                card.body().addWidget(fila)
            self._root.addWidget(card)
            self._root.addStretch(1)
        elif dto.confirmacion is None and self._routine is None and self._agenda is None:
            # Estado vacío: composición óptica al ~38 %, sin tarjeta redundante.
            # Alineado al MISMO eje que el saludo: un solo eje por superficie.
            self._root.addStretch(3)
            block = _empty_block(self._ember_state)
            self._empty_ember = block.findChild(EmberIndicator)
            self._root.addWidget(block)
            self._root.addStretch(5)
        else:
            self._root.addStretch(1)

        estado = QLabel(dto.estado_linea)
        estado.setObjectName("statusLine")
        estado.setAlignment(Qt.AlignmentFlag.AlignLeft)
        self._root.addWidget(estado)

    def set_routine(self, snapshot: RoutineDay | None) -> None:
        self._routine = snapshot
        self._routine_error = None
        if self._last_dto is not None:
            position = self._scroll.verticalScrollBar().value()
            self.render(self._last_dto, self._last_banner)
            self._scroll.verticalScrollBar().setValue(position)

    def show_routine_error(self, text: str) -> None:
        self._routine_error = text
        if self._last_dto is not None:
            self.render(self._last_dto, self._last_banner)

    def set_agenda(self, snapshot: AgendaDay | None) -> None:
        self._agenda = snapshot
        self._agenda_error = None
        if self._last_dto is not None:
            position = self._scroll.verticalScrollBar().value()
            self.render(self._last_dto, self._last_banner)
            self._scroll.verticalScrollBar().setValue(position)

    def show_agenda_error(self, text: str) -> None:
        self._agenda_error = text
        if self._last_dto is not None:
            self.render(self._last_dto, self._last_banner)


def _empty_block(ember_state: str = "serena") -> QWidget:
    """Bloque de presencia del estado vacío: brasa + dos líneas, sobre el eje
    izquierdo de la columna (el mismo del saludo). Sin tarjeta redundante: el
    vacío se acompaña, no se decora."""
    block = QWidget()
    layout = QVBoxLayout(block)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(10)
    ember = EmberIndicator(diameter=32)
    # Coherente con la disponibilidad global: hueca (sin_conexion) cuando ASUNA
    # está sin proveedor; serena en condiciones normales.
    ember.set_state(ember_state if ember_state in EmberIndicator.STATES else "serena")
    layout.addWidget(ember, 0, Qt.AlignmentFlag.AlignLeft)
    primary = QLabel("No tienes recordatorios para hoy.")
    primary.setObjectName("emptyBody")
    primary.setAlignment(Qt.AlignmentFlag.AlignLeft)
    layout.addWidget(primary)
    secondary = QLabel("Si algo surge, aquí estaré.")
    secondary.setObjectName("meta")
    secondary.setAlignment(Qt.AlignmentFlag.AlignLeft)
    layout.addWidget(secondary)
    return block


def _clear(layout) -> None:  # noqa: ANN001
    """Vaciado compartido: desliga del padre antes de destruir (sin esto, el
    contenido retirado se sigue pintando encima)."""
    limpiar(layout)
