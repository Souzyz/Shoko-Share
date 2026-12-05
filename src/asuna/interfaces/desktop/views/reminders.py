"""Vista «Recordatorios» (C7.5): DIRIGIDA por `RemindersSnapshot`.

No consume `PresentationFacade`, SQLite ni servicios: solo pinta snapshots
inmutables y emite intenciones (señales Qt). El `RemindersController` posee el
estado, la concurrencia y las referencias versionadas. Sistema visual Brasa 2.1
«Constancia»: columna central, secciones Pendientes/Hoy/Próximos/Historial,
editor estructurado, confirmación ámbar responsive. Sin emojis, colores ni
sombras nuevos; todo PlainText.
"""

from __future__ import annotations

from datetime import date, time

from PySide6.QtCore import QPointF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (
    QFontMetrics,
    QPainter,
    QPalette,
    QTextLayout,
    QTextOption,
)
from PySide6.QtWidgets import (
    QAbstractSpinBox,
    QButtonGroup,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from asuna.interfaces.desktop.controllers.reminders import (
    RemindersSnapshot,
    RemindersState,
)
from asuna.interfaces.desktop.icons import make_icon
from asuna.interfaces.desktop.widgets.calendario import CalendarioMensual
from asuna.interfaces.desktop.widgets.cards import (
    Card,
    make_banner,
    sub_surface,
)
from asuna.interfaces.desktop.widgets import metricas
from asuna.interfaces.desktop.widgets.composicion import (
    aplicar_metricas,
    asegurar_visible,
    asegurar_visible_tras_asentar,
    encadenar_tabulacion,
    fila_fluida,
    focos_en_orden,
    limpiar,
)
from asuna.interfaces.desktop.widgets.ember import EmberIndicator
from asuna.interfaces.desktop.widgets.fechas import ACCESOS_RAPIDOS, fecha_humana
from asuna.interfaces.desktop.widgets.paginacion import bloque_cargar_mas
from asuna.interfaces.desktop.widgets.horarios import ULTIMO_MINUTO, minutos_de
from asuna.interfaces.desktop.widgets.resumen import resumen_borrador
from asuna.interfaces.desktop.widgets.texto import (
    ElidedLine,
    TwoLineElided,
    plain,
)
from asuna.interfaces.desktop.widgets.ruedas import (
    RuedaDiaMes,
    RuedaHoras,
    RuedaIntervalo,
)
from asuna.interfaces.presentation.dtos import (
    ReminderRecurrenceKind,
    StructuredReminderDraft,
)
from asuna.interfaces.presentation.refs import ReminderRef

COLUMN_MAX = metricas.COLUMNA_MAX
_CONFIRM_MAX = metricas.CONFIRMACION_MAX
_NEW_ICON = "#A99FA8"
_META_DOT = "#D9A441"  # punto ámbar de atraso (confirm token; no color nuevo)

# Copy de estado del proveedor sin conexión (los recordatorios son LOCALES).
_OFFLINE_LINES = (
    "No puedo conversar por ahora.\n"
    "Tus recordatorios viven en esta computadora y siguen en marcha."
)

_RECURRENCE_ORDER = (
    (ReminderRecurrenceKind.ONCE, "Una vez"),
    (ReminderRecurrenceKind.DAILY, "Cada día"),
    (ReminderRecurrenceKind.WEEKLY, "Cada semana"),
    (ReminderRecurrenceKind.MONTHLY, "Cada mes"),
    (ReminderRecurrenceKind.INTERVAL, "Por intervalo"),
)
_WEEKDAYS = ("L", "M", "X", "J", "V", "S", "D")
_WEEKDAY_FULL = (
    "lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo",
)

_ESTADO_HISTORIAL = {
    "completed": "Completado",
    "cancelled": "Cancelado",
    "failed": "No se pudo avisar",
}
_ALL_LOADED = "Ya están todos tus recordatorios activos."


# Los widgets de texto viven en `widgets/texto.py` (los comparten Memoria y
# las tarjetas de Hoy); aquí se reexportan para no romper importaciones.
_plain = plain


def _make_safe_focus(widget):  # noqa: ANN001
    """Callback de foco tolerante: si el widget ya se destruyó, no hace nada."""

    def _apply() -> None:
        try:
            widget.setFocus()
        except RuntimeError:
            pass  # el widget se reconstruyó/destruyó entre tanto

    return _apply



def _scrub_props(widget) -> None:  # noqa: ANN001
    """Borra sincrónicamente las propiedades que pueden retener contenido u
    horario personal: descripción/nombre accesibles y tooltip."""
    widget.setAccessibleDescription("")
    widget.setAccessibleName("")
    widget.setToolTip("")


def _scrub_widget(widget) -> None:  # noqa: ANN001
    """Borra el contenido de un widget y sus hijos ANTES de destruirlo: texto de
    QLabel/QLineEdit/spin/date/time/TwoLineElided Y las propiedades accesibles y
    tooltips (recursivo). No basta con retirarlo del layout: el contenido debe
    irse de inmediato (privacidad)."""
    for child in (widget, *widget.findChildren(QWidget)):
        _scrub_props(child)
        if isinstance(child, (QLabel, TwoLineElided)):
            child.clear()
        elif isinstance(child, (QLineEdit, QAbstractSpinBox)):
            child.clear()  # limpia el lineEdit interno (spin/date/time)
        elif isinstance(child, QPushButton) and child.objectName() == "recToggle":
            child.setText("")  # toggles del selector: llevan el horario elegido


def _clear(layout) -> None:  # noqa: ANN001
    """Vaciado compartido con scrub previo. Desligar del padre ANTES de
    `deleteLater` no es opcional: sacarlo del layout no basta, sigue siendo
    hijo y se pinta encima con su geometría vieja hasta que el bucle de eventos
    curse la destrucción diferida."""
    limpiar(layout, _scrub_widget)


class RemindersView(QWidget):
    """Vista data-driven. Emite intenciones; nunca toca dominio."""

    create_requested = Signal()
    edit_requested = Signal(object)         # ReminderRef
    complete_requested = Signal(object)     # ReminderRef
    cancel_requested = Signal(object)       # ReminderRef
    snooze_requested = Signal(object, int)  # ReminderRef, minutos
    preview_requested = Signal(object)      # StructuredReminderDraft
    confirm_requested = Signal()
    reject_requested = Signal()
    cancel_editor_requested = Signal()
    toggle_history_requested = Signal()
    reload_requested = Signal()
    load_more_requested = Signal()  # «Cargar más»: siguiente página

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._expanded: tuple[str, str] | None = None  # (reminder_id, "snooze"|"cancel")
        self._last: RemindersSnapshot | None = None
        self._new_button: QPushButton | None = None
        self._load_more_button: QPushButton | None = None
        # True solo durante un re-render LOCAL (expansión de una fila): la
        # pista de foco del snapshot no se vuelve a aplicar en ese caso.
        self._render_local = False
        # Render INCREMENTAL de la paginación: tarjetas de sección vivas,
        # filas por sección, línea de contexto e índice donde empieza la cola
        # (paginación + historial + resorte).
        self._section_cards: dict[str, Card] = {}
        self._section_count: dict[str, int] = {}
        self._context_label: QLabel | None = None
        self._cola_inicio: int | None = None
        self._had_form = False  # editor/confirmación en el render anterior
        # Editor VIVO entre renders (ver `render`): None cuando no hay editor
        # abierto o cuando la superficie se purgó.
        self._editor_widget: "_ReminderEditor | None" = None

        outer = QHBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        body = QWidget()
        body_row = QHBoxLayout(body)
        body_row.setContentsMargins(48, 0, 48, 0)
        body_row.addStretch(1)
        self._column = QWidget()
        self._column.setMaximumWidth(COLUMN_MAX)
        self._col = QVBoxLayout(self._column)
        self._col.setContentsMargins(0, 56, 0, 24)
        self._col.setSpacing(16)
        body_row.addWidget(self._column, 20)
        body_row.addStretch(1)
        self._scroll.setWidget(body)
        outer.addWidget(self._scroll, 1)
        self._outer_row = body_row
        self._aplicar_metricas()

    # ------------------------------------------------------------------

    def _ancho_ventana(self) -> int:
        window = self.window()
        return window.width() if window is not None else self.width()

    def _aplicar_metricas(self) -> None:
        aplicar_metricas(
            self._ancho_ventana(),
            fila_exterior=self._outer_row, columna_layout=self._col,
        )

    def resizeEvent(self, event) -> None:  # noqa: ANN001
        self._aplicar_metricas()
        super().resizeEvent(event)

    def _confirm_width(self) -> int:
        return metricas.ancho_confirmacion(self._ancho_ventana())

    def purge(self) -> None:
        """Scrub Qt INMEDIATO del contenido visible (privacidad al ocultar): borra
        el text() de TODOS los descendientes (QLabel, QLineEdit, spin/date/time,
        TwoLineElided) Y las propiedades accesibles (accessibleDescription/
        accessibleName) y tooltips derivados de datos, recursivamente; olvida
        `_last` y las expansiones. No los destruye: así una referencia retenida a
        un widget viejo queda vacía de inmediato y sigue vacía tras
        `processEvents` (el siguiente render los reemplaza)."""
        self._last = None
        self._expanded = None
        self._load_more_button = None
        self._section_cards = {}
        self._section_count = {}
        self._cola_inicio = None
        # Un editor purgado ya no se reutiliza: su contenido acaba de borrarse y
        # el próximo render debe reconstruirlo desde almacenamiento.
        self._editor_widget = None
        for w in self.findChildren(QWidget):
            _scrub_props(w)
        for lbl in self.findChildren(QLabel):  # incluye ElidedLine (QLabel)
            lbl.clear()
        for le in self.findChildren(QLineEdit):
            le.clear()
        for sb in self.findChildren(QAbstractSpinBox):
            sb.clear()
        for tl in self.findChildren(TwoLineElided):
            tl.clear()
        for b in self.findChildren(QPushButton):
            # Los toggles del selector llevan el horario elegido en su texto
            # (día, hora, día del mes, intervalo): se van con todo lo demás.
            if b.objectName() == "recToggle":
                b.setText("")

    def render(self, snapshot: RemindersSnapshot) -> None:
        if self._puede_anexar(snapshot):
            self._render_incremental(snapshot)
            return
        self._last = snapshot
        self._section_cards = {}
        self._section_count = {}
        self._context_label = None
        self._cola_inicio = None
        # El editor abierto SOBREVIVE al render: se saca del layout antes de
        # limpiarlo y se vuelve a colocar. Sin esto, el refresco periódico del
        # contexto temporal reconstruiría el formulario cada minuto y se
        # perdería lo que el usuario lleva escrito, elegido y enfocado.
        reusar = (
            self._editor_widget is not None
            and snapshot.editor is not None
            and snapshot.confirmacion is None
            and snapshot.estado is not RemindersState.ERROR
        )
        if reusar:
            self._col.removeWidget(self._editor_widget)
        # Si el foco está en un hijo que va a reconstruirse, se limpia ANTES de
        # destruirlo: así Qt no re-dirige el foco arbitrariamente (p. ej. al
        # QScrollArea) y la restauración explícita de abajo prevalece. El editor
        # reutilizado se excluye: su foco es del usuario y no se toca.
        fw = self.focusWidget()
        if fw is not None and self.isAncestorOf(fw) and not (
            reusar and self._en_editor(fw)
        ):
            fw.clearFocus()
        _clear(self._col)
        if not reusar:
            self._editor_widget = None
        if snapshot.disponibilidad in ("sin_conexion", "no_disponible"):
            self._col.addWidget(make_banner(_OFFLINE_LINES))
        if snapshot.estado is RemindersState.ERROR:
            self._render_error(snapshot)
            return
        self._render_header(snapshot)
        if snapshot.aviso:
            self._col.addWidget(make_banner(snapshot.aviso))
        if snapshot.editor is not None and snapshot.confirmacion is None:
            self._col.addWidget(self._build_editor(snapshot))
        if snapshot.confirmacion is not None:
            self._col.addWidget(self._build_confirmation(snapshot))
        self._render_sections(snapshot)
        self._col.addStretch(1)
        # Restauración razonable del foco: si el editor/confirmación acaba de
        # cerrarse, devuelve el foco al botón «Nuevo recordatorio». Se re-afirma
        # tras el ciclo de eventos porque la destrucción diferida de los widgets
        # viejos puede re-dirigir el foco (p. ej. al QScrollArea).
        has_form = snapshot.editor is not None or snapshot.confirmacion is not None
        if self._had_form and not has_form and self._new_button is not None:
            self._new_button.setFocus()
            QTimer.singleShot(0, _make_safe_focus(self._new_button))
        self._had_form = has_form
        self._aplicar_foco(snapshot)

    def _aplicar_foco(self, snapshot: RemindersSnapshot) -> None:
        """Pista de foco del snapshot (paginación): «Cargar más» mientras
        carga o tras un fallo; la primera fila nueva al llegar la página. Un
        re-render LOCAL (expansión de una fila) no mueve el foco."""
        if not snapshot.foco or self._render_local:
            return
        kind, _, valor = snapshot.foco.partition(":")
        target: QWidget | None = None
        if kind == "fila":
            target = next(
                (
                    w for w in self.findChildren(QFrame)
                    if w.property("recordatorio_fila") == valor
                ),
                None,
            )
        elif kind == "cargar_mas":
            filas = [
                w for w in self.findChildren(QFrame)
                if w.objectName() == "reminderRow"
            ]
            target = self._load_more_button or (filas[-1] if filas else None)
        if target is not None:
            target.setFocus()
            QTimer.singleShot(0, _make_safe_focus(target))
            # El destino puede quedar bajo el pliegue: a la vista ahora y tras
            # asentarse el layout (filas recién anexadas sin geometría aún).
            asegurar_visible_tras_asentar(target)

    # ------------------------------------------------------------------

    def _render_header(self, snapshot: RemindersSnapshot) -> None:
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        title = _plain("Recordatorios", "display", wrap=False)
        row.addWidget(title)
        row.addStretch(1)
        nuevo = QPushButton("  Nuevo recordatorio")
        nuevo.setObjectName("sessionsNew")
        nuevo.setIcon(make_icon("anadir", _NEW_ICON, 16))
        nuevo.setIconSize(QSize(16, 16))
        nuevo.setFixedHeight(36)
        nuevo.setCursor(Qt.CursorShape.PointingHandCursor)
        nuevo.setEnabled(snapshot.puede_crear)
        nuevo.setAccessibleName("Nuevo recordatorio")
        nuevo.clicked.connect(self.create_requested)
        self._new_button = nuevo
        row.addWidget(nuevo, 0, Qt.AlignmentFlag.AlignVCenter)
        self._col.addLayout(row)
        self._context_label = _plain(self._context_line(snapshot), "contextLine")
        self._col.addWidget(self._context_label)

    @staticmethod
    def _context_line(s: RemindersSnapshot) -> str:
        # Con paginación, las tuplas llevan solo lo cargado: la frase usa los
        # totales REALES por sección cuando el tablero los trae.
        if any(s.totales):
            pend, hoy, camino = s.totales
        else:
            hoy = len(s.hoy)
            camino = len(s.proximos)
            pend = len(s.pendientes)
        if s.cargando and s.estado is RemindersState.LOADING:
            return "Un momento…"
        if pend and not hoy and not camino:
            return f"Hay {pend} esperándote." if pend > 1 else "Hay 1 esperándote."
        if not hoy and not camino and not pend:
            return "Tu tiempo está despejado."
        partes = []
        if hoy:
            partes.append(f"{hoy} para hoy" if hoy != 1 else "1 para hoy")
        if camino:
            partes.append(f"{camino} en camino" if camino != 1 else "1 en camino")
        return "Tienes " + " y ".join(partes) + "."

    def _render_error(self, snapshot: RemindersSnapshot) -> None:
        self._col.addWidget(_plain("Recordatorios", "display", wrap=False))
        self._col.addWidget(make_banner("No pude cargar tus recordatorios."))
        retry = QPushButton("Reintentar")
        retry.setObjectName("ghost")
        retry.setCursor(Qt.CursorShape.PointingHandCursor)
        retry.clicked.connect(self.reload_requested)
        holder = QHBoxLayout()
        holder.setContentsMargins(0, 0, 0, 0)
        holder.addWidget(retry)
        holder.addStretch(1)
        self._col.addLayout(holder)
        self._col.addStretch(1)

    def _render_sections(self, snapshot: RemindersSnapshot) -> None:
        has_any = bool(
            snapshot.pendientes or snapshot.hoy or snapshot.proximos
        )
        if not has_any and snapshot.editor is None and snapshot.confirmacion is None:
            self._render_empty(snapshot)
            return
        self._add_section("PENDIENTES", snapshot.pendientes)
        self._add_section("HOY", snapshot.hoy)
        self._add_section("PRÓXIMOS", snapshot.proximos)
        self._agregar_cola(snapshot)

    # ------------------------------------------------------------------
    # Paginación: cola de la columna y render incremental
    # ------------------------------------------------------------------

    def _agregar_cola(self, snapshot: RemindersSnapshot) -> None:
        """Cola de la columna: bloque «Cargar más» e historial (el resorte lo
        añade `render`)."""
        self._cola_inicio = self._col.count()
        self._add_load_more(snapshot)
        self._add_history(snapshot)

    def _quitar_cola(self) -> bool:
        """Retira el resorte y todo lo que va desde el inicio de la cola
        (paginación e historial), con scrub. Devuelve si «Cargar más» tenía
        el foco."""
        tenia_foco = False
        boton = self._load_more_button
        if boton is not None:
            fw = self.focusWidget()
            tenia_foco = fw is not None and fw is boton
        inicio = self._cola_inicio if self._cola_inicio is not None else self._col.count()
        while self._col.count() > inicio:
            item = self._col.takeAt(self._col.count() - 1)
            widget = item.widget()
            sub = item.layout()
            if widget is not None:
                _scrub_widget(widget)
                widget.setParent(None)
                widget.deleteLater()
            elif sub is not None:
                _clear(sub)
                sub.setParent(None)
                sub.deleteLater()
        self._load_more_button = None
        self._cola_inicio = None
        return tenia_foco

    def _puede_anexar(self, snapshot: RemindersSnapshot) -> bool:
        """True si el snapshot nuevo es el anterior MÁS filas al final de las
        secciones (tablero en reposo, sin editor ni expansión, misma cabecera):
        entonces basta anexar. Cualquier otra diferencia reconstruye todo."""
        previo = self._last
        if previo is None or self._render_local or self._cola_inicio is None:
            return False
        if self._expanded is not None or self._editor_widget is not None:
            return False
        if snapshot.estado is not RemindersState.READY:
            return False
        if previo.estado is not RemindersState.READY:
            return False
        if snapshot.editor is not None or snapshot.confirmacion is not None:
            return False
        if previo.editor is not None or previo.confirmacion is not None:
            return False
        if (snapshot.disponibilidad, snapshot.aviso) != (
            previo.disponibilidad, previo.aviso
        ):
            return False
        if not (previo.pendientes or previo.hoy or previo.proximos):
            return False
        if not (snapshot.pendientes or snapshot.hoy or snapshot.proximos):
            return False
        pares = (
            (previo.pendientes, snapshot.pendientes),
            (previo.hoy, snapshot.hoy),
            (previo.proximos, snapshot.proximos),
        )
        ultimo = max(i for i, (viejas, _n) in enumerate(pares) if viejas)
        for i, (viejas, nuevas) in enumerate(pares):
            if i < ultimo and nuevas != viejas:
                return False
            if i == ultimo and nuevas[: len(viejas)] != viejas:
                return False
        return True

    def _render_incremental(self, snapshot: RemindersSnapshot) -> None:
        """Render INCREMENTAL (paginación): conserva las filas construidas,
        anexa solo las nuevas (creando la sección que aparece), actualiza la
        cabecera en sitio y reconstruye la cola. Coste ∝ página."""
        previo = self._last
        self._last = snapshot
        tenia_foco = self._quitar_cola()
        if self._new_button is not None:
            self._new_button.setEnabled(snapshot.puede_crear)
        if self._context_label is not None:
            self._context_label.setText(self._context_line(snapshot))
        secciones = (
            ("PENDIENTES", previo.pendientes, snapshot.pendientes),
            ("HOY", previo.hoy, snapshot.hoy),
            ("PRÓXIMOS", previo.proximos, snapshot.proximos),
        )
        for titulo, viejas, nuevas in secciones:
            if len(nuevas) <= len(viejas):
                continue
            card = self._section_cards.get(titulo)
            if card is None:
                card = Card()
                card.add_title(titulo)
                self._section_cards[titulo] = card
                self._section_count[titulo] = 0
                self._col.addWidget(card)
            tramo = card.tramo()  # la página nueva, en su propio tramo
            for item in nuevas[len(viejas):]:
                if self._section_count[titulo]:
                    tramo.addWidget(_separator())
                tramo.addWidget(self._row(item))
                self._section_count[titulo] += 1
        self._agregar_cola(snapshot)
        self._col.addStretch(1)
        self._had_form = False
        if tenia_foco and not snapshot.foco and self._load_more_button is not None:
            self._load_more_button.setFocus()
        self._aplicar_foco(snapshot)

    def _add_load_more(self, snapshot: RemindersSnapshot) -> None:
        self._load_more_button = None
        bloque, boton = bloque_cargar_mas(
            snapshot.paginacion, sustantivo="recordatorios",
            on_click=self.load_more_requested, texto_final=_ALL_LOADED,
        )
        if bloque is not None:
            self._col.addWidget(bloque)
        self._load_more_button = boton

    def _render_empty(self, snapshot: RemindersSnapshot) -> None:
        if snapshot.cargando:
            # La línea de contexto ya dice «Un momento…»: repetirlo en medio
            # de la pantalla era señal duplicada. Solo la brasa pensando, en
            # el eje del contenido (un solo eje por superficie).
            block = QWidget()
            lay = QVBoxLayout(block)
            lay.setContentsMargins(0, 0, 0, 0)
            ember = EmberIndicator(diameter=24)
            ember.set_state("pensando")
            lay.addWidget(ember, 0, Qt.AlignmentFlag.AlignLeft)
            self._col.addStretch(2)
            self._col.addWidget(block)
            self._col.addStretch(3)
            return
        # Vacío acompañado sobre el eje izquierdo de la columna (el mismo del
        # encabezado), como el bloque de presencia de Hoy.
        block = QWidget()
        lay = QVBoxLayout(block)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)
        ember = EmberIndicator(diameter=32)
        ember.set_state("serena")
        lay.addWidget(ember, 0, Qt.AlignmentFlag.AlignLeft)
        primary = _plain("Nada pendiente por ahora.", "emptyBody", wrap=False)
        primary.setAlignment(Qt.AlignmentFlag.AlignLeft)
        lay.addWidget(primary)
        secondary = _plain("Cuando quieras, agenda el primero.", "meta", wrap=False)
        secondary.setAlignment(Qt.AlignmentFlag.AlignLeft)
        lay.addWidget(secondary)
        self._col.addStretch(2)
        self._col.addWidget(block)
        self._col.addStretch(3)

    def _add_section(self, titulo: str, items) -> None:  # noqa: ANN001
        if not items:
            return
        card = Card()
        card.add_title(titulo)
        # Primera página en UN tramo; cada «Cargar más» añade su tramo.
        tramo = card.tramo()
        for i, item in enumerate(items):
            if i:
                tramo.addWidget(_separator())
            tramo.addWidget(self._row(item))
        self._col.addWidget(card)
        self._section_cards[titulo] = card
        self._section_count[titulo] = len(items)

    def _add_history(self, snapshot: RemindersSnapshot) -> None:
        total = snapshot.historial_total
        if total == 0:
            return
        if not snapshot.mostrar_historial:
            toggle = QPushButton(f"Mostrar historial · {total}")
            toggle.setObjectName("plain")
            toggle.setCursor(Qt.CursorShape.PointingHandCursor)
            toggle.clicked.connect(self.toggle_history_requested)
            row = QHBoxLayout()
            row.setContentsMargins(0, 0, 0, 0)
            row.addWidget(toggle)
            row.addStretch(1)
            self._col.addLayout(row)
            return
        card = Card()
        card.add_title("HISTORIAL")
        for i, item in enumerate(snapshot.historial):
            if i:
                card.body().addWidget(_separator())
            card.body().addWidget(self._history_row(item))
        if total > 50:
            card.body().addWidget(_separator())
            card.body().addWidget(_plain("Se muestran los 50 más recientes.", "meta"))
        self._col.addWidget(card)
        toggle = QPushButton("Ocultar historial")
        toggle.setObjectName("plain")
        toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        toggle.clicked.connect(self.toggle_history_requested)
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(toggle)
        row.addStretch(1)
        self._col.addLayout(row)

    # ------------------------------------------------------------------
    # Filas
    # ------------------------------------------------------------------

    def _row(self, item) -> QWidget:  # noqa: ANN001
        holder = QFrame()
        holder.setObjectName("reminderRow")
        holder.setProperty("recordatorio_fila", item.reminder_id)  # id técnico
        # Foco REAL de teclado en la fila: TabFocus + borde Brasa reservado
        # (QSS `#reminderRow:focus`; no desplaza el layout).
        holder.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        # Descripción accesible: el lector anuncia el contenido en su contexto
        # (pantalla privada del usuario). No viaja a logs ni repr.
        holder.setAccessibleName(f"Recordatorio: {item.cuando}")
        holder.setAccessibleDescription(item.contenido)
        wrap = QVBoxLayout(holder)
        wrap.setContentsMargins(0, 0, 0, 0)
        wrap.setSpacing(6)

        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(12)
        cuando = _plain(item.cuando, "meta", wrap=False)
        cuando.setFixedWidth(self._cuando_width())  # 112 amplio / 96 a 900
        cuando.setAlignment(Qt.AlignmentFlag.AlignTop)
        row.addWidget(cuando)

        col = QVBoxLayout()
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(2)
        col.addWidget(TwoLineElided(item.contenido))  # 2 líneas + elipsis real
        col.addWidget(self._meta_line(item))
        row.addLayout(col, 1)

        if item.procesando:
            # claimed: sin acciones (notificación en curso).
            pass
        else:
            # Alineadas ARRIBA, con la hora y la primera línea del contenido:
            # centradas quedaban flotando a media altura de una fila de dos
            # líneas y rompían la lectura horizontal.
            arriba = Qt.AlignmentFlag.AlignTop
            if item.puede_completar:
                row.addWidget(
                    self._icon("completar", "Completar",
                               lambda _=False, it=item: self.complete_requested.emit(
                                   _ref(it))), 0, arriba
                )
            if item.puede_posponer:
                row.addWidget(
                    self._icon("posponer", "Posponer",
                               lambda _=False, it=item: self._toggle_expand(
                                   it.reminder_id, "snooze")), 0, arriba
                )
            if item.puede_editar:
                row.addWidget(
                    self._icon("editar", "Editar",
                               lambda _=False, it=item: self.edit_requested.emit(
                                   _ref(it))), 0, arriba
                )
            if item.puede_cancelar:
                row.addWidget(
                    self._icon("cancelar", "Cancelar recordatorio",
                               lambda _=False, it=item: self._toggle_expand(
                                   it.reminder_id, "cancel")), 0, arriba
                )
        wrap.addLayout(row)

        if self._expanded == (item.reminder_id, "snooze"):
            wrap.addLayout(self._snooze_row(item))
        elif self._expanded == (item.reminder_id, "cancel"):
            wrap.addLayout(self._cancel_row(item))
        return holder

    def _cuando_width(self) -> int:
        window = self.window()
        w = window.width() if window is not None else self.width()
        return 96 if w < 1200 else 112

    def _meta_line(self, item) -> QWidget:  # noqa: ANN001
        """Línea meta: [● Atrasado] [Aviso solicitado] [Procesando…] · recurrencia.
        El punto ámbar nunca es la única señal (siempre acompaña «Atrasado»). La
        recurrencia va en una línea con ElideRight y tooltip SOLO si se trunca
        (dato no sensible)."""
        holder = QWidget()
        row = QHBoxLayout(holder)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(6)
        if item.atrasado:
            dot = QLabel()
            dot.setFixedSize(6, 6)
            dot.setStyleSheet(f"background-color: {_META_DOT}; border-radius: 3px;")
            row.addWidget(dot, 0, Qt.AlignmentFlag.AlignVCenter)
        parts: list[str] = []
        if item.atrasado:
            parts.append("Atrasado")
        if item.estado == "delivered":
            parts.append("Aviso solicitado")  # solo la solicitud, jamás "lo viste"
        if item.procesando:
            parts.append("Procesando…")
        if parts:
            # Los ESTADOS van enteros y en una línea: ni se eliden (una elipsis
            # escondería «Atrasado») ni envuelven (apretados a lo alto junto a
            # la recurrencia se leían rotos). El ancho de la fila lo absorbe la
            # recurrencia, que sí puede elidir.
            row.addWidget(_plain(" · ".join(parts) + " · ", "meta", wrap=False))
        row.addWidget(ElidedLine(item.recurrencia, "meta", allow_tooltip=True), 1)
        return holder

    def _history_row(self, item) -> QWidget:  # noqa: ANN001
        holder = QWidget()
        holder.setFixedHeight(40)  # fila de historial de 40 px
        row = QHBoxLayout(holder)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(12)
        # Contenido: una línea elidida, SIN tooltip (es contenido sensible).
        row.addWidget(ElidedLine(item.contenido, "meta", allow_tooltip=False), 1)
        estado = _ESTADO_HISTORIAL.get(item.estado, item.estado)
        if item.estado == "failed":
            dot = QLabel()
            dot.setFixedSize(6, 6)
            dot.setStyleSheet(f"background-color: {_META_DOT}; border-radius: 3px;")
            row.addWidget(dot, 0, Qt.AlignmentFlag.AlignVCenter)
        row.addWidget(_plain(estado, "meta", wrap=False))
        # Fecha REAL de actualización (completado/cancelado/fallido); si falta
        # por una inconsistencia, ausencia segura «—»: JAMÁS se reutiliza la
        # fecha originalmente programada.
        row.addWidget(_plain(item.actualizado or "—", "meta", wrap=False))
        return holder

    def _snooze_row(self, item):  # noqa: ANN001
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        row.addWidget(_plain("Posponer:", "meta", wrap=False))
        for label, minutes in (("10 min", 10), ("30 min", 30), ("1 hora", 60)):
            b = QPushButton(label)
            b.setObjectName("ghost")
            b.setMinimumHeight(32)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.clicked.connect(
                lambda _=False, it=item, m=minutes: self._do_snooze(it, m)
            )
            row.addWidget(b)
        cancela = QPushButton("Cancela")
        cancela.setObjectName("plain")
        cancela.clicked.connect(lambda: self._toggle_expand(None, None))
        row.addWidget(cancela)
        row.addStretch(1)
        return row

    def _cancel_row(self, item):  # noqa: ANN001
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        row.addWidget(_plain("¿Cancelo este recordatorio?", "meta", wrap=False))
        si = QPushButton("Sí, cancélalo")
        si.setObjectName("ghost")
        si.setMinimumHeight(32)
        si.clicked.connect(lambda _=False, it=item: self._do_cancel(it))
        row.addWidget(si)
        no = QPushButton("No")
        no.setObjectName("plain")
        no.clicked.connect(lambda: self._toggle_expand(None, None))
        row.addWidget(no)
        row.addStretch(1)
        return row

    def _do_snooze(self, item, minutes: int) -> None:  # noqa: ANN001
        self._expanded = None
        self.snooze_requested.emit(_ref(item), minutes)

    def _do_cancel(self, item) -> None:  # noqa: ANN001
        self._expanded = None
        self.cancel_requested.emit(_ref(item))

    def _toggle_expand(self, reminder_id, kind) -> None:  # noqa: ANN001
        target = (reminder_id, kind) if reminder_id is not None else None
        self._expanded = None if self._expanded == target else target
        # Re-render local desde el último snapshot (interacción pura de vista, sin
        # round-trip al controlador).
        if self._last is not None:
            self._render_local = True
            try:
                self.render(self._last)
            finally:
                self._render_local = False

    def _icon(self, name: str, tip: str, slot) -> QPushButton:  # noqa: ANN001
        b = QPushButton()
        b.setObjectName("iconGhost")
        b.setIcon(make_icon(name, "#A99FA8", 18))
        b.setIconSize(QSize(18, 18))
        b.setFixedSize(36, 36)
        b.setToolTip(tip)
        b.setAccessibleName(tip)
        b.setCursor(Qt.CursorShape.PointingHandCursor)
        b.clicked.connect(slot)
        return b

    # ------------------------------------------------------------------
    # Editor y confirmación
    # ------------------------------------------------------------------

    def _en_editor(self, widget: QWidget) -> bool:
        editor = self._editor_widget
        return editor is not None and (
            widget is editor or editor.isAncestorOf(widget)
        )

    def _build_editor(self, snapshot: RemindersSnapshot) -> QWidget:
        if self._editor_widget is not None:
            # Reutilización: el formulario sigue siendo el mismo; solo cambian
            # el contexto temporal, el aviso y si está ocupado.
            self._editor_widget.actualizar(
                snapshot.editor,
                contexto=snapshot.contexto,
                zona_horaria=snapshot.zona_horaria,
                busy=snapshot.ocupado,
            )
            return self._editor_widget
        self._editor_widget = _ReminderEditor(
            snapshot.editor,
            contexto=snapshot.contexto,
            zona_horaria=snapshot.zona_horaria,
            on_preview=self.preview_requested.emit,
            on_cancel=self.cancel_editor_requested.emit,
            busy=snapshot.ocupado,
        )
        return self._editor_widget

    def _build_confirmation(self, snapshot: RemindersSnapshot) -> QWidget:
        view = snapshot.confirmacion
        card = QFrame()
        card.setObjectName("confirmCard")
        card.setFixedWidth(self._confirm_width())
        lay = QVBoxLayout(card)
        lay.setContentsMargins(24, 20, 24, 20)
        lay.setSpacing(8)
        title = _plain("CONFIRMACIÓN", "cardTitle", wrap=False)
        lay.addWidget(title)
        lay.addSpacing(4)
        lead = "Voy a agendar:" if view.operacion == "crear" else (
            "Voy a cambiar este recordatorio a:"
        )
        lay.addWidget(_plain(lead, "body"))
        for line in view.lineas:
            if line.strip().startswith("Contenido:"):
                lay.addWidget(sub_surface(line))
            else:
                lay.addWidget(_plain(line, "meta"))
        lay.addSpacing(8)
        row = QHBoxLayout()
        row.setSpacing(8)
        si = QPushButton("Sí")
        si.setObjectName("primary")
        no = QPushButton("No")
        no.setObjectName("ghost")
        cancela = QPushButton("Cancela")
        cancela.setObjectName("plain")
        for b in (si, no, cancela):
            b.setEnabled(view.puede_confirmar)
            b.setMinimumHeight(32)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            row.addWidget(b)
        si.setMinimumWidth(64)
        no.setMinimumWidth(64)
        si.clicked.connect(self.confirm_requested)
        no.clicked.connect(self.reject_requested)
        cancela.clicked.connect(self.cancel_editor_requested)
        row.addStretch(1)
        lay.addLayout(row)
        holder = QWidget()
        h = QHBoxLayout(holder)
        h.setContentsMargins(0, 0, 0, 0)
        h.addWidget(card)
        h.addStretch(1)
        return holder


def _ref(item) -> ReminderRef:  # noqa: ANN001
    return ReminderRef(
        reminder_id=item.reminder_id,
        row_version=item.row_version,
        expected_status=item.estado,
    )


def _separator() -> QWidget:
    from asuna.interfaces.desktop.widgets.composicion import separador
    return separador()


class _ReminderEditor(QFrame):
    """Formulario estructurado. Produce un `StructuredReminderDraft`; jamás una
    frase para el parser. Enter = Vista previa; Esc = Cancelar.

    Los valores en curso viven AQUÍ (fecha, hora, días, día del mes,
    intervalo): el borrador del controlador solo los siembra al abrir. Así
    cambiar de recurrencia no pierde la hora ya elegida y un refresco del
    contexto temporal —que ocurre solo mientras el editor está abierto— puede
    actualizar las ayudas sin tocar lo que el usuario lleva escrito.

    El contexto temporal llega SIEMPRE de la fachada (`ReminderEditorContextDTO`)
    o no llega: esta vista nunca lee el reloj del sistema ni la configuración.
    Sin contexto vigente degrada a neutro (§A7): los atajos de fecha se
    deshabilitan, el calendario deja de marcar pasados y el resumen no afirma
    proximidad.
    """

    SIN_CONTEXTO = "Puedo calcular estos atajos en cuanto recupere la fecha."
    SIN_HORA_HOY = "Hoy ya no queda tiempo por delante."

    def __init__(  # noqa: ANN001
        self,
        editor,
        *,
        contexto=None,
        zona_horaria: str = "",
        on_preview,
        on_cancel,
        busy,
    ) -> None:
        super().__init__()
        self.setObjectName("card")
        self._on_preview = on_preview
        self._on_cancel = on_cancel
        self._contexto = contexto
        self._zona = zona_horaria
        # Valores en curso (el borrador solo los siembra).
        self._fecha = editor.fecha
        self._hora = editor.hora
        self._dias_iniciales = tuple(editor.dias_semana or ())
        self._dia_mes = editor.dia_mes
        self._intervalo = editor.intervalo_min
        self._calendario_abierto = False
        self._calendario: CalendarioMensual | None = None
        self._chips: dict[str, QPushButton] = {}
        self._days: list[QPushButton] = []
        lay = QVBoxLayout(self)
        horizontal, vertical = metricas.relleno_tarjeta(_ancho_ventana(self))
        lay.setContentsMargins(horizontal, vertical, horizontal, vertical)
        # Ritmo apretado a propósito: cada punto de spacing se multiplica por
        # ~12 huecos y decide si las acciones caben a 900×600 sin desplazar.
        lay.setSpacing(6)
        self._lay = lay
        titulo = "NUEVO RECORDATORIO" if editor.modo == "crear" else "EDITAR RECORDATORIO"
        lay.addWidget(_plain(titulo, "cardTitle", wrap=False))

        lay.addWidget(_plain("Qué te recuerdo", "meta", wrap=False))
        self._content = QLineEdit(editor.contenido)
        self._content.setObjectName("chatInput")
        self._content.setPlaceholderText("Escríbelo con tus palabras…")
        self._content.setMaxLength(240)
        self._content.setAccessibleName("Qué te recuerdo")
        self._content.returnPressed.connect(self._emit_preview)  # Enter = preview
        lay.addWidget(self._content)

        # Recurrencia (toggles exclusivos) en fila FLUIDA: las cinco etiquetas
        # suman 765 px de mínimo, más que la columna a 900×600. En una fila
        # rígida eso obligaba a scroll horizontal —prohibido— y empeoraba al
        # 125 %/150 % de escalado; así envuelven a dos líneas sin encoger.
        self._kind = editor.recurrencia
        self._rec_group = QButtonGroup(self)
        self._rec_group.setExclusive(True)
        self._rec_buttons: dict[str, QPushButton] = {}
        for kind, label in _RECURRENCE_ORDER:
            b = QPushButton(label)
            b.setObjectName("recToggle")
            b.setCheckable(True)
            b.setMinimumHeight(metricas.OBJETIVO_MINIMO)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.setChecked(kind.value == self._kind)
            b.clicked.connect(lambda _=False, k=kind.value: self._set_kind(k))
            self._rec_group.addButton(b)
            self._rec_buttons[kind.value] = b
        lay.addWidget(fila_fluida(list(self._rec_buttons.values())))

        # Campos condicionales.
        self._fields = QWidget()
        self._fields_lay = QVBoxLayout(self._fields)
        self._fields_lay.setContentsMargins(0, 0, 0, 0)
        self._fields_lay.setSpacing(8)
        lay.addWidget(self._fields)
        self._editor = editor
        self._build_fields()

        # Resumen vivo (nunca afirma que algo quedó agendado, §3.6) y zona
        # horaria REAL del contexto comparten renglón: son la misma frase
        # temporal —cuándo y en qué reloj—, y juntarlas ahorra una línea que a
        # 900×600 decide si las acciones caben sin desplazar.
        pie_temporal = QHBoxLayout()
        pie_temporal.setSpacing(12)
        self._resumen = _plain("", "meta")
        self._resumen.setAccessibleName("Resumen del recordatorio")
        pie_temporal.addWidget(self._resumen, 1)
        self._zona_label = _plain("", "meta", wrap=False)
        pie_temporal.addWidget(
            self._zona_label, 0, Qt.AlignmentFlag.AlignTop
        )
        lay.addLayout(pie_temporal)

        # Ranura fija para el aviso: así un aviso que llega después no obliga a
        # reconstruir el editor (y perder lo que el usuario lleva escrito).
        self._aviso_slot = QVBoxLayout()
        self._aviso_slot.setContentsMargins(0, 0, 0, 0)
        self._aviso_slot.setSpacing(0)
        lay.addLayout(self._aviso_slot)
        self._pintar_aviso(editor.aviso)
        self._pintar_zona()
        self._actualizar_resumen()

        btns = QHBoxLayout()
        btns.setSpacing(8)
        self._preview_btn = QPushButton("Vista previa")
        self._preview_btn.setObjectName("primary")
        self._preview_btn.setFixedHeight(36)
        self._preview_btn.setMinimumWidth(76)
        self._preview_btn.clicked.connect(self._emit_preview)
        cancelar = QPushButton("Cancelar")
        cancelar.setObjectName("plain")
        cancelar.setMinimumHeight(metricas.OBJETIVO_MINIMO)
        cancelar.clicked.connect(lambda: on_cancel())
        self._cancel_btn = cancelar
        btns.addWidget(self._preview_btn)
        btns.addWidget(cancelar)
        btns.addStretch(1)
        lay.addLayout(btns)
        self._ordenar_tabulacion()

        # Mientras hay una operación en vuelo (preview/guardado) se deshabilitan
        # TODOS los controles del editor (contenido, recurrencia, días, fecha,
        # hora, intervalo, vista previa, cancelar): no se puede cambiar el
        # borrador localmente mientras se procesa otro.
        self.setEnabled(not busy)
        if not busy:
            self._content.setFocus()

    def _set_kind(self, kind: str) -> None:
        # Cambiar de recurrencia NO borra lo ya elegido: la hora sobrevive al
        # cambio y cada modo muestra solo los campos que el núcleo usa.
        self._kind = kind
        self._build_fields()
        self._actualizar_resumen()
        self._ordenar_tabulacion()

    def _ordenar_tabulacion(self) -> None:
        """Orden DELIBERADO: contenido → recurrencia → campos del modo →
        Vista previa → Cancelar. Sin esto, los campos reconstruidos al cambiar
        de recurrencia se tabulaban al final, detrás de «Cancelar», porque
        nacieron después que los botones."""
        if not hasattr(self, "_cancel_btn"):
            return   # todavía se está construyendo el editor
        cadena = [self._content]
        cadena += [self._rec_buttons[k] for k in self._rec_buttons]
        cadena += focos_en_orden(self._fields)
        cadena += [self._preview_btn, self._cancel_btn]
        encadenar_tabulacion(cadena)

    # -- contexto temporal --------------------------------------------------

    def _hoy(self) -> date | None:
        """El «hoy» del contexto, o None si no hay contexto vigente (§A7).
        Jamás se deduce de otra fuente."""
        return self._contexto.ahora_local.date() if self._contexto else None

    def _queda_hora_hoy(self) -> bool:
        if self._contexto is None:
            return False
        return minutos_de(self._contexto.ahora_local.time()) < ULTIMO_MINUTO

    # -- campos por recurrencia --------------------------------------------

    def _build_fields(self) -> None:
        _clear(self._fields_lay)
        self._chips = {}
        self._days = []
        self._calendario = None
        self._rueda_horas: RuedaHoras | None = None
        self._rueda_dia: RuedaDiaMes | None = None
        self._rueda_intervalo: RuedaIntervalo | None = None
        self._boton_calendario: QPushButton | None = None
        if self._kind == "once":
            self._fields_lay.addWidget(_plain("Fecha", "meta", wrap=False))
            # El calendario desplegado OCUPA el lugar de los accesos rápidos
            # (no se suma): a 900×600 el editor sigue cabiendo sin scroll.
            if self._calendario_abierto:
                # Alineado a la izquierda y a su tamaño natural: estirarlo a
                # toda la columna separaría ‹ y › a medio metro a 1920.
                self._fields_lay.addWidget(_wrap_row(self._build_calendario()))
                self._fields_lay.addWidget(
                    _wrap_row(self._build_boton_calendario())
                )
            else:
                # Atajos y «Elegir otra fecha» COMPARTEN fila adaptable: a 1920
                # van en una línea y a 900 envuelven sin encoger objetivos.
                self._fields_lay.addWidget(fila_fluida(
                    [*self._build_chips(), self._build_boton_calendario()]
                ))
            self._fields_lay.addWidget(self._labeled("Hora", self._build_horas()))
        elif self._kind == "daily":
            self._fields_lay.addWidget(self._labeled("Hora", self._build_horas()))
        elif self._kind == "weekly":
            days_row = QHBoxLayout()
            days_row.setSpacing(8)
            for i, letra in enumerate(_WEEKDAYS):
                d = QPushButton(letra)
                d.setObjectName("recToggle")
                # Toggle de UN carácter: el padding horizontal de 12 px del
                # recToggle general dejaba ~8 px útiles en 32 px y RECORTABA
                # los flancos de la «M» de martes, cuyo centro visible es una
                # «V» (hallazgo P1 de la auditoría visual). La marca activa la
                # regla QSS específica que retira ese padding.
                d.setProperty("dia", True)
                d.setCheckable(True)
                d.setFixedSize(32, 32)
                d.setChecked(i in self._dias_iniciales)
                d.setAccessibleName(_WEEKDAY_FULL[i])  # «lunes»…«domingo»
                d.setToolTip(_WEEKDAY_FULL[i])
                d.clicked.connect(self._dias_cambiados)
                self._days.append(d)
                days_row.addWidget(d)
            days_row.addStretch(1)
            self._fields_lay.addWidget(self._labeled("Días", _wrap(days_row)))
            self._fields_lay.addWidget(self._labeled("Hora", self._build_horas()))
        elif self._kind == "monthly":
            self._rueda_dia = RuedaDiaMes(valor=self._dia_mes)
            self._rueda_dia.dia_cambiado.connect(self._dia_mes_cambiado)
            self._fields_lay.addWidget(
                self._labeled("Día del mes", self._rueda_dia)
            )
            self._fields_lay.addWidget(self._labeled("Hora", self._build_horas()))
        else:  # interval
            self._rueda_intervalo = RuedaIntervalo(valor=self._intervalo)
            self._rueda_intervalo.intervalo_cambiado.connect(
                self._intervalo_cambiado
            )
            self._fields_lay.addWidget(
                self._labeled("Cada", self._rueda_intervalo)
            )

    def _build_horas(self) -> QWidget:
        self._rueda_horas = RuedaHoras(valor=self._hora)
        self._rueda_horas.hora_cambiada.connect(self._hora_cambiada)
        return self._rueda_horas

    def _build_chips(self) -> list[QPushButton]:
        """Los cuatro accesos rápidos, SOLO en «Una vez». Se resuelven con el
        «hoy» del contexto en el momento del clic; sin contexto se deshabilitan
        en vez de suponer una fecha."""
        for clave, etiqueta, _resolver in ACCESOS_RAPIDOS:
            chip = QPushButton(etiqueta)
            chip.setObjectName("recToggle")
            chip.setCheckable(True)
            chip.setMinimumSize(
                metricas.OBJETIVO_MINIMO, metricas.OBJETIVO_MINIMO
            )
            chip.setCursor(Qt.CursorShape.PointingHandCursor)
            chip.clicked.connect(lambda _=False, c=clave: self._elegir_acceso(c))
            self._chips[clave] = chip
        self._refrescar_chips()
        return list(self._chips.values())

    def _refrescar_chips(self) -> None:
        """Estado de los chips SIN reconstruirlos: un refresco del contexto no
        puede robar el foco ni cambiar lo elegido."""
        hoy = self._hoy()
        for clave, etiqueta, resolver in ACCESOS_RAPIDOS:
            chip = self._chips.get(clave)
            if chip is None:
                continue
            if hoy is None:
                chip.setEnabled(False)
                chip.setChecked(False)
                chip.setAccessibleName(f"{etiqueta}, sin fecha disponible")
                chip.setToolTip(self.SIN_CONTEXTO)
                continue
            destino = resolver(hoy)
            disponible = clave != "hoy" or self._queda_hora_hoy()
            chip.setEnabled(disponible)
            chip.setChecked(self._fecha == destino)
            chip.setAccessibleName(f"{etiqueta}, {fecha_humana(destino)}")
            chip.setToolTip(
                fecha_humana(destino) if disponible else self.SIN_HORA_HOY
            )

    def _build_boton_calendario(self) -> QPushButton:
        boton = QPushButton(
            "Ocultar el calendario" if self._calendario_abierto
            else "Elegir otra fecha"
        )
        boton.setObjectName("recToggle")
        boton.setCheckable(True)
        boton.setChecked(self._calendario_abierto)
        boton.setMinimumHeight(metricas.OBJETIVO_MINIMO)
        boton.setCursor(Qt.CursorShape.PointingHandCursor)
        boton.setAccessibleName("Elegir otra fecha en el calendario")
        if self._hoy() is None and self._fecha is None:
            # Sin «hoy» y sin fecha elegida no hay mes que mostrar; decirlo es
            # más honesto que abrir un calendario anclado a una fecha supuesta.
            boton.setEnabled(False)
            boton.setToolTip(self.SIN_CONTEXTO)
        else:
            boton.clicked.connect(self._alternar_calendario)
        self._boton_calendario = boton
        return boton

    def _build_calendario(self) -> CalendarioMensual:
        self._calendario = CalendarioMensual(
            hoy=self._hoy(), seleccion=self._fecha
        )
        self._calendario.fecha_elegida.connect(self._fecha_del_calendario)
        self._calendario.plegar_solicitado.connect(self._plegar_calendario)
        return self._calendario

    # -- intenciones locales ------------------------------------------------

    def _alternar_calendario(self) -> None:
        self._calendario_abierto = not self._calendario_abierto
        self._build_fields()
        if self._calendario is not None:
            self._calendario.setFocus()
        elif self._boton_calendario is not None:
            self._boton_calendario.setFocus()

    def _plegar_calendario(self) -> None:
        """Esc dentro del calendario: pliega ANTES de cancelar el editor."""
        self._calendario_abierto = False
        self._build_fields()
        self._devolver_foco_al_calendario()

    def _fecha_del_calendario(self, fecha: date) -> None:
        self._fecha = fecha
        self._calendario_abierto = False
        self._build_fields()
        self._devolver_foco_al_calendario()
        self._actualizar_resumen()

    def _devolver_foco_al_calendario(self) -> None:
        """Tras plegar: el foco vuelve al botón y la vista se desplaza hasta
        dejarlo visible. Devolver el foco no sirve de nada si el control quedó
        fuera de la ventana tras encoger el bloque."""
        if self._boton_calendario is None:
            return
        self._boton_calendario.setFocus()
        asegurar_visible(self._boton_calendario)

    def _elegir_acceso(self, clave: str) -> None:
        hoy = self._hoy()
        if hoy is None:
            return  # sin contexto no se resuelve ningún atajo
        resolver = next(r for c, _e, r in ACCESOS_RAPIDOS if c == clave)
        self._fecha = resolver(hoy)
        self._refrescar_chips()
        self._actualizar_resumen()

    def _hora_cambiada(self, valor: time) -> None:
        self._hora = valor
        self._actualizar_resumen()

    def _dia_mes_cambiado(self, valor: int) -> None:
        self._dia_mes = valor
        self._actualizar_resumen()

    def _intervalo_cambiado(self, valor: int) -> None:
        self._intervalo = valor
        self._actualizar_resumen()

    def _dias_cambiados(self) -> None:
        self._dias_iniciales = self._dias_actuales()
        self._actualizar_resumen()

    def _dias_actuales(self) -> tuple[int, ...]:
        if not self._days:
            return self._dias_iniciales
        return tuple(i for i, b in enumerate(self._days) if b.isChecked())

    # -- texto vivo ---------------------------------------------------------

    def _actualizar_resumen(self) -> None:
        self._resumen.setText(resumen_borrador(
            self._kind,
            fecha=self._fecha,
            hora=self._hora,
            dias_semana=self._dias_actuales(),
            dia_mes=self._dia_mes,
            intervalo_min=self._intervalo,
            hoy=self._hoy(),
        ))

    def _pintar_zona(self) -> None:
        """Zona horaria REAL del contexto, en tono meta. Sin la coletilla «solo
        lectura»: nada en este bloque sugiere que se pueda editar, y decirlo
        era ruido administrativo. Si aún no la conocemos, no aparece."""
        self._zona_label.setText(self._zona or "")
        self._zona_label.setVisible(bool(self._zona))

    def _pintar_aviso(self, aviso: str | None) -> None:
        _clear(self._aviso_slot)
        if aviso:
            self._aviso_slot.addWidget(make_banner(aviso))

    # -- refresco en sitio (contexto/aviso/ocupado) -------------------------

    def actualizar(self, editor, *, contexto, zona_horaria, busy) -> None:  # noqa: ANN001
        """Aplica un snapshot NUEVO sin reconstruir el formulario: lo que el usuario
        lleva escrito o elegido se conserva intacto. Es lo que permite que el
        contexto se refresque cada minuto sin arruinar la edición."""
        self._editor = editor
        self._contexto = contexto
        self._zona = zona_horaria
        self._refrescar_chips()
        if self._boton_calendario is not None and not self._boton_calendario.isEnabled():
            if self._hoy() is not None or self._fecha is not None:
                # El contexto volvió: el calendario ya tiene dónde anclarse.
                self._build_fields()
        if self._calendario is not None:
            self._calendario.actualizar_contexto(
                hoy=self._hoy(), seleccion=self._fecha
            )
        self._pintar_zona()
        self._pintar_aviso(editor.aviso)
        self._actualizar_resumen()
        self.setEnabled(not busy)
        self._ordenar_tabulacion()

    def _labeled(self, label: str, widget: QWidget) -> QWidget:
        holder = QWidget()
        lay = QVBoxLayout(holder)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(4)
        lay.addWidget(_plain(label, "meta", wrap=False))
        lay.addWidget(widget)
        return holder

    def keyPressEvent(self, event) -> None:  # noqa: ANN001
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self._emit_preview()
            return
        if event.key() == Qt.Key.Key_Escape:
            # Cancela UNA sola vez y purga (el controlador rehace el render sin
            # editor; un segundo Escape ya no encuentra editor).
            self._on_cancel()
            return
        super().keyPressEvent(event)

    def _emit_preview(self) -> None:
        self._on_preview(self._draft())

    def _draft(self) -> StructuredReminderDraft:
        """El borrador lleva EXACTAMENTE los valores vigentes; un dato que falta
        viaja como None y lo dictamina el dominio (`NEEDS_TIME`…), la vista no
        rellena huecos con supuestos."""
        kind = ReminderRecurrenceKind(self._kind)
        fecha = hora = None
        dias: tuple[int, ...] = ()
        dom = None
        intervalo = None
        if self._kind == "once":
            fecha = self._fecha
            hora = self._hora
        elif self._kind == "daily":
            hora = self._hora
        elif self._kind == "weekly":
            dias = self._dias_actuales()
            hora = self._hora
        elif self._kind == "monthly":
            dom = self._dia_mes
            hora = self._hora
        else:
            intervalo = self._intervalo
        return StructuredReminderDraft(
            contenido=self._content.text().strip(),
            recurrencia=kind, fecha=fecha, hora=hora,
            dias_semana=dias, dia_mes=dom, intervalo_min=intervalo,
        )


def _ancho_ventana(widget: QWidget) -> int:
    ventana = widget.window()
    return ventana.width() if ventana is not None else widget.width()


def _wrap(layout) -> QWidget:  # noqa: ANN001
    holder = QWidget()
    holder.setLayout(layout)
    return holder


def _wrap_row(widget: QWidget) -> QWidget:
    """Un widget alineado a la izquierda sin estirarse a todo el ancho."""
    holder = QWidget()
    row = QHBoxLayout(holder)
    row.setContentsMargins(0, 0, 0, 0)
    row.addWidget(widget)
    row.addStretch(1)
    return holder
