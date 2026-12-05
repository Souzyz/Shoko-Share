"""Vista «Memoria» (C8): Brasa 2.1 · Confianza. Data-driven por
`MemorySnapshot`; emite intenciones y jamás toca núcleo/SQLite.

Privacidad estructural:
- La lista en reposo solo muestra etiquetas everyday (truncadas) y velos.
- El detalle revelado es de SOLO lectura con `NoTextInteraction` (sin
  selección ni copia) y filete shield.
- El editor de corrección permite la selección interna necesaria para editar,
  pero BLOQUEA toda salida de contenido: copiar, cortar, Ctrl+Insert,
  Shift+Delete, menú contextual y el MIME derivado de la selección (drag
  saliente). Pegar ENTRANTE sí se permite. Al purgar se limpian texto,
  selección e historial de undo/redo: Ctrl+Z no recupera nada.
- `purge()` borra síncronamente texto, accessibleName/accessibleDescription y
  tooltips de TODOS los descendientes, antes de cualquier `deleteLater`.
- Sin tooltips de contenido; sin IDs/versiones/términos técnicos visibles.
"""

from __future__ import annotations

from PySide6.QtCore import QMimeData, Qt, QTimer, Signal
from PySide6.QtWidgets import QSizePolicy
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from asuna.interfaces.desktop.controllers.memory import (
    MemorySnapshot,
    MemoryState,
)
from asuna.interfaces.desktop.icons import make_icon
from asuna.interfaces.desktop.widgets.texto import ElidedLine
from asuna.interfaces.desktop.widgets.cards import (
    Card,
    label,
    make_banner,
    sub_surface,
)
from asuna.interfaces.desktop.widgets.composicion import (
    aplicar_metricas,
    asegurar_visible_tras_asentar,
    fila_fluida,
    limpiar,
)
from asuna.interfaces.desktop.widgets import metricas
from asuna.interfaces.desktop.widgets.ember import EmberIndicator
from asuna.interfaces.desktop.widgets.paginacion import bloque_cargar_mas

# UI-4-A · Memoria era la ÚNICA de las cinco superficies que no consumía
# `metricas`: duplicaba el ancho de columna a mano y escribía las alturas de
# control como literales. Mismo número, dos sitios donde cambiarlo.
COLUMN_MAX = metricas.COLUMNA_MAX
# UI-4-A · la rejilla del inventario. El escudo mide lo mismo siempre y su
# hueco se reserva aunque no haya escudo: si no, en la misma lista el texto
# empieza en dos sitios distintos según la fila sea protegida o no.
_ESCUDO_PX = 18
_FILA_RELLENO = 8
_FILA_ESPACIO = 12
_VER, _MOSTRAR = "Ver", "Mostrar"
# UI-4-B · medida de lectura del contenido revelado y del editor: la misma
# que el hilo de Conversación. `metricas.HILO_MAX` estrena consumidor. Las
# tarjetas de confirmación usan `metricas.ancho_confirmacion`, como la de
# Conversación. Ninguna de las dos cambia nada a 900: la columna es más
# estrecha que los topes; a 1920 desaparecen las líneas de ~900 px.
_LECTURA_MAX = metricas.HILO_MAX
# Alto del editor en LÍNEAS de su propia fuente, por rango. Antes tomaba el
# sizeHint por defecto de QTextEdit (256×192): una caja grande casi vacía.
_LINEAS_EDITOR = {
    metricas.RANGO_COMPACTO: 5, metricas.RANGO_MEDIO: 7, metricas.RANGO_AMPLIO: 8,
}
_SHIELD = "#9C8AC9"  # token shield (privacidad), ya existente en el tema
# Espejo de MAX_CONTENT_CHARS del núcleo: el widget IMPIDE superar el límite
# (escritura, pegado, reemplazo de selección); controlador y fachada vuelven a
# validar como defensa; jamás se trunca en silencio una corrección enviada.
_MAX_CHARS = 2000

# Copy cerrada de la superficie.
_EMPTY_PRIMARY = "Aún no me has pedido recordar nada."
_EMPTY_SECONDARY = "Cuando quieras, dímelo en la conversación."
_LOADING = "Un momento…"
_PROTECTED_TITLE = "Tu memoria está protegida y cerrada."
_PROTECTED_SECONDARY = "Sigo aquí para lo demás."
_RETRY = "Reintentar"
_HIDE_LINE = "Se ocultará solo al salir o en un momento."
_HIDE_SOON = "Se ocultará en unos segundos."
_ACCESS_QUESTION = "Es un dato especialmente protegido. ¿Te lo muestro?"
_ACCESS_NOTE = "Se ocultará solo en un momento."
_FORGET_TITLE = "OLVIDAR"
_FORGET_LEAD = "Voy a olvidar exactamente lo que ves arriba."
_FORGET_BODY = "Dejaré de usarlo y mencionarlo."
_FORGET_NOTE = (
    "Los respaldos anteriores pueden conservar una copia cifrada hasta su "
    "rotación."
)
_ALL_LOADED = "Ya están todos tus recuerdos."


def _scrub_props(widget) -> None:  # noqa: ANN001
    widget.setAccessibleDescription("")
    widget.setAccessibleName("")
    widget.setToolTip("")


def _scrub_widget(widget) -> None:  # noqa: ANN001
    """Borra contenido y propiedades accesibles de un widget y sus hijos ANTES
    de destruirlo (privacidad: no basta con retirarlo del layout)."""
    for child in (widget, *widget.findChildren(QWidget)):
        _scrub_props(child)
        if isinstance(child, QLabel):
            child.clear()
        elif isinstance(child, QTextEdit):
            child.clear()
            child.document().clearUndoRedoStacks()


def _clear(layout) -> None:  # noqa: ANN001
    """Vaciado compartido con scrub previo: borra contenido y accesibles, y
    DESLIGA del padre antes de destruir (un huérfano se seguiría pintando)."""
    limpiar(layout, _scrub_widget)


def _make_safe_focus(widget):  # noqa: ANN001
    """Callback de foco tolerante: si el widget ya se destruyó, no hace nada."""

    def _apply() -> None:
        try:
            widget.setFocus()
        except RuntimeError:
            pass

    return _apply



class _MemoryRow(QFrame):
    """Fila del inventario: enfocable por teclado; Enter/Return activa
    Ver/Mostrar exactamente una vez (el botón no duplica: no maneja Enter y la
    tecla sube a la fila).

    UI-4-A · `revelado` marca la fila cuyo detalle está abierto. Antes no se
    marcaba de ninguna forma: lo único que la delataba era el panel que
    aparece debajo, y en una lista larga eso no se ve de un vistazo. La señal
    es la MISMA que ya usa la fila de sesión activa —superficie `ember_soft`
    más filete `ember` a la izquierda—, que no depende solo del color."""

    def __init__(self, memory_id: str, on_activate, *,  # noqa: ANN001
                 revelado: bool = False) -> None:
        super().__init__()
        self.setObjectName("memoryRow")
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.setProperty("memoria_fila", memory_id)  # id técnico, no contenido
        self.setProperty("revelado", "true" if revelado else "false")
        self._on_activate = on_activate

    def keyPressEvent(self, event) -> None:  # noqa: ANN001
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self._on_activate()
            return
        super().keyPressEvent(event)


class _MemoryEditor(QTextEdit):
    """Editor de corrección: selección interna permitida (necesaria para
    editar) con TODA salida de contenido bloqueada."""

    def __init__(self, text: str, *, on_preview, on_cancel) -> None:  # noqa: ANN001
        super().__init__()
        self.setObjectName("memoryEditor")
        self.setAcceptRichText(False)
        self.setPlainText(text)
        self.setTabChangesFocus(True)
        self._on_preview = on_preview
        self._on_cancel = on_cancel

    def createMimeDataFromSelection(self) -> QMimeData:
        # ÚNICA fuente del MIME de selección (copiar, cortar y drag saliente):
        # vacío SIEMPRE. Nada sale del editor.
        return QMimeData()

    def _available_chars(self) -> int:
        seleccion = len(self.textCursor().selectedText())
        return _MAX_CHARS - (len(self.toPlainText()) - seleccion)

    def insertFromMimeData(self, source) -> None:  # noqa: ANN001
        # Pegar ENTRANTE permitido, pero el widget impide superar el límite
        # (un pegado enorme se acota al espacio disponible).
        texto = source.text() if source.hasText() else ""
        disponibles = self._available_chars()
        if disponibles <= 0 or not texto:
            return
        acotado = QMimeData()
        acotado.setText(texto[:disponibles])
        super().insertFromMimeData(acotado)

    def contextMenuEvent(self, event) -> None:  # noqa: ANN001
        event.accept()  # sin menú contextual (copiar/cortar quedarían ahí)

    def keyPressEvent(self, event) -> None:  # noqa: ANN001
        key = event.key()
        mods = event.modifiers()
        ctrl = bool(mods & Qt.KeyboardModifier.ControlModifier)
        shift = bool(mods & Qt.KeyboardModifier.ShiftModifier)
        if ctrl and key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self._on_preview()
            return
        if key == Qt.Key.Key_Escape:
            self._on_cancel()
            return
        if ctrl and key in (Qt.Key.Key_C, Qt.Key.Key_X):
            event.accept()
            return  # copiar/cortar bloqueados
        if ctrl and key == Qt.Key.Key_Insert:
            event.accept()
            return  # Ctrl+Insert (copiar) bloqueado
        if shift and key == Qt.Key.Key_Delete:
            event.accept()
            return  # Shift+Delete (cortar) bloqueado
        # Límite de escritura: una tecla que INSERTA texto no puede superar el
        # tope (borrar/navegar/atajos pasan siempre).
        entrante = event.text()
        if entrante and (
            entrante.isprintable() or key in (Qt.Key.Key_Return, Qt.Key.Key_Enter)
        ):
            if self._available_chars() - len(entrante) < 0:
                event.accept()
                return
        super().keyPressEvent(event)

    def scrub(self) -> None:
        """Purga: texto, selección e historial de undo/redo (Ctrl+Z no
        recupera nada) y propiedades accesibles."""
        self.clear()
        self.document().clearUndoRedoStacks()
        cursor = self.textCursor()
        cursor.clearSelection()
        self.setTextCursor(cursor)
        _scrub_props(self)


class MemoryView(QWidget):
    """Vista data-driven. Señales de intención; sin lógica de negocio."""

    reveal_requested = Signal(str)
    draft_changed = Signal(str)  # borrador vivo (síncrono; jamás a logs)
    confirm_access_requested = Signal()
    cancel_access_requested = Signal()
    hide_detail_requested = Signal()
    begin_correction_requested = Signal()
    preview_requested = Signal(str)
    cancel_editor_requested = Signal()
    confirm_requested = Signal()
    reject_requested = Signal()            # «No»: rechazo explícito (exclusión)
    cancel_correction_requested = Signal()  # «Cancelar»/Esc: SIN exclusión
    begin_forget_requested = Signal()
    confirm_forget_requested = Signal()
    cancel_forget_requested = Signal()
    reload_requested = Signal()
    load_more_requested = Signal()  # «Cargar más»: siguiente página

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._last: MemorySnapshot | None = None
        self._last_estado: MemoryState | None = None
        self._editor: _MemoryEditor | None = None
        self._built: dict[str, QWidget] = {}
        self._group_titles: dict[str, QWidget] = {}
        # Render INCREMENTAL de la paginación: tarjetas por categoría vivas y
        # bloque «Cargar más» vigente (la cola de la columna).
        self._group_cards: dict[str, Card] = {}
        self._paginacion_widget: QWidget | None = None
        # Ancho común de la acción, medido UNA vez por render con el estilo
        # real (depende de la fuente y de la escala, no de un número mágico).
        self._ancho_accion: int | None = None
        # UI-4-B · piezas vivas que siguen el ancho de la ventana entre
        # renders: tarjetas de confirmación (acceso, corrección, olvido), el
        # editor y el cuerpo del detalle. Y el editor EN SITIO: lo necesario
        # para reflejar un cambio de estado sin reconstruirlo.
        self._tarjetas_confirmacion: list[QWidget] = []
        self._editor_card_vivo: QWidget | None = None
        self._detalle_cuerpo: QLabel | None = None
        self._editor_en_sitio: dict | None = None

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
        self._col.setSpacing(16)
        row.addWidget(column, 20)
        row.addStretch(1)
        self._scroll.setWidget(body)
        outer.addWidget(self._scroll)
        self._outer_row = row
        self._aplicar_metricas()

    def _ancho_ventana(self) -> int:
        window = self.window()
        return window.width() if window is not None else self.width()

    def _aplicar_metricas(self) -> None:
        ancho = self._ancho_ventana()
        aplicar_metricas(
            ancho, fila_exterior=self._outer_row, columna_layout=self._col,
        )
        # UI-4-A · el relleno de una tarjeta de grupo sigue el rango, como en
        # Recordatorios y Estado. A 1920 es el mismo 24/20 de siempre; a 900 y
        # 1366 se aprieta (16/12 y 22/18), que es justo donde el inventario no
        # cabía de un vistazo. Se reaplica en cada `resizeEvent` porque las
        # tarjetas viven entre renders (paginación incremental).
        for card in self._group_cards.values():
            try:
                self._rellenar(card, ancho)
            except RuntimeError:
                continue          # la tarjeta ya se destruyó
        # UI-4-B · las medidas de lectura y de confirmación, reaplicadas: las
        # piezas viven entre renders y la ventana cambia sin render.
        confirmacion = metricas.ancho_confirmacion(ancho)
        for tarjeta in list(self._tarjetas_confirmacion):
            try:
                tarjeta.setMaximumWidth(confirmacion)
            except RuntimeError:
                self._tarjetas_confirmacion.remove(tarjeta)
        if self._editor_card_vivo is not None:
            try:
                self._editor_card_vivo.setMaximumWidth(_LECTURA_MAX)
            except RuntimeError:
                self._editor_card_vivo = None
        if self._editor is not None:
            try:
                self._proporcionar_editor(self._editor, ancho)
            except RuntimeError:
                self._editor = None
        if self._detalle_cuerpo is not None:
            try:
                self._detalle_cuerpo.setMaximumWidth(_LECTURA_MAX)
            except RuntimeError:
                self._detalle_cuerpo = None

    @staticmethod
    def _rellenar(card: Card, ancho_ventana: int) -> None:
        horizontal, vertical = metricas.relleno_tarjeta(ancho_ventana)
        card.body().setContentsMargins(horizontal, vertical, horizontal, vertical)

    @staticmethod
    def _proporcionar_editor(editor: QTextEdit, ancho_ventana: int) -> None:
        """Alto por líneas de la fuente REAL del editor (la del QSS, que se
        aplica al pulir), más su relleno y su borde. Se mide con el widget ya
        pulido: antes de eso la fuente es otra."""
        editor.ensurePolished()
        lineas = _LINEAS_EDITOR[metricas.rango(ancho_ventana)]
        alto = editor.fontMetrics().lineSpacing() * lineas + 2 * (8 + 2) + 4
        editor.setFixedHeight(alto)

    def resizeEvent(self, event) -> None:  # noqa: ANN001
        self._aplicar_metricas()
        super().resizeEvent(event)

    def keyPressEvent(self, event) -> None:  # noqa: ANN001
        # Escape ejecuta EXACTAMENTE una intención según el estado (si el
        # editor tiene el foco, él mismo consume Esc y esta ruta no se toca).
        if event.key() == Qt.Key.Key_Escape and self._last is not None:
            estado = self._last.estado
            if estado is MemoryState.ACCESS_PROMPT:
                self.cancel_access_requested.emit()
            elif estado is MemoryState.REVEALED:
                self.hide_detail_requested.emit()
            elif estado is MemoryState.EDITING:
                self.cancel_editor_requested.emit()
            elif estado is MemoryState.PENDING_CONFIRMATION:
                self.cancel_correction_requested.emit()  # SIN exclusión
            elif estado is MemoryState.FORGET_PROMPT:
                self.cancel_forget_requested.emit()
            else:
                super().keyPressEvent(event)
                return
            return
        super().keyPressEvent(event)

    # ------------------------------------------------------------------
    # Puerto de render / purga
    # ------------------------------------------------------------------

    def purge(self) -> None:
        """Scrub Qt INMEDIATO: texto, editor (incluido undo/redo y selección),
        propiedades accesibles y tooltips de TODOS los descendientes; olvida
        el snapshot. Las referencias retenidas quedan vacías al instante y
        siguen vacías tras `processEvents`."""
        self._last = None
        if self._editor is not None:
            try:
                self._editor.scrub()
            except RuntimeError:
                pass
            self._editor = None
        for w in self.findChildren(QWidget):
            _scrub_props(w)
        for lbl in self.findChildren(QLabel):
            lbl.clear()
        for te in self.findChildren(QTextEdit):
            te.clear()
            te.document().clearUndoRedoStacks()

    def render(self, snapshot: MemorySnapshot) -> None:
        if self._puede_anexar(snapshot):
            self._render_incremental(snapshot)
            return
        if self._actualizar_editor_en_sitio(snapshot):
            return
        self._last = snapshot
        self._editor = None
        self._editor_en_sitio = None
        self._editor_card_vivo = None
        self._detalle_cuerpo = None
        self._tarjetas_confirmacion = []
        self._ancho_accion = None      # la fuente pudo cambiar entre renders
        self._built: dict[str, QWidget] = {}
        self._group_titles: dict[str, QWidget] = {}
        self._group_cards = {}
        self._paginacion_widget = None
        fw = self.focusWidget()
        if fw is not None and self.isAncestorOf(fw):
            fw.clearFocus()
        _clear(self._col)

        self._render_header(snapshot)
        if snapshot.aviso and snapshot.estado is not MemoryState.ERROR:
            self._col.addWidget(make_banner(snapshot.aviso))

        # Slot activo: acceso reforzado / editor / tarjeta de corrección.
        # Sin bandera de alineación a propósito: con `maximumWidth` puesto,
        # un QVBoxLayout da a la tarjeta min(disponible, tope) y la deja a la
        # izquierda; con AlignLeft la encogería a su sizeHint.
        if snapshot.acceso is not None:
            self._col.addWidget(self._access_card(snapshot))
        elif snapshot.editor is not None:
            self._col.addWidget(self._editor_card(snapshot))
        elif snapshot.confirmacion is not None:
            self._col.addWidget(self._confirm_card(snapshot))

        estado = snapshot.estado
        if estado is MemoryState.UNAVAILABLE:
            self._center_block(self._protected_block())
        elif estado is MemoryState.ERROR:
            self._col.addWidget(make_banner(snapshot.aviso or "No pude abrir tu memoria."))
            retry = QPushButton(_RETRY)
            retry.setObjectName("ghost")
            retry.setMinimumHeight(metricas.OBJETIVO_MINIMO)
            retry.setCursor(Qt.CursorShape.PointingHandCursor)
            retry.clicked.connect(self.reload_requested)
            holder = QWidget()
            hrow = QHBoxLayout(holder)
            hrow.setContentsMargins(0, 0, 0, 0)
            hrow.addWidget(retry)
            hrow.addStretch(1)
            self._col.addWidget(holder)
            self._col.addStretch(1)
        elif snapshot.cargando and not snapshot.grupos:
            self._center_block(self._loading_block())
        elif not snapshot.grupos:
            self._center_block(self._empty_block())
        else:
            for group in snapshot.grupos:
                self._col.addWidget(self._group_card(group, snapshot))
            self._igualar_acciones(self._acciones_de(self))
            self._agregar_cola(snapshot)
        # UI-4-B · con las piezas ya puestas y pulidas: sus medidas.
        self._aplicar_metricas()
        self._apply_focus(snapshot)
        self._last_estado = snapshot.estado

    # ------------------------------------------------------------------
    # UI-4-B · el editor sobrevive a un cambio de estado
    # ------------------------------------------------------------------

    def _actualizar_editor_en_sitio(self, snapshot: MemorySnapshot) -> bool:
        """True si el snapshot nuevo es el anterior con el editor en OTRO
        estado —`expira_pronto` (a los 50 s), `aviso` u `ocupado`— y con el
        contenido que el propio editor tiene ahora (el controlador devuelve el
        borrador vivo). Entonces se refleja el estado sin reconstruir: el
        borrador ya se conservaba, pero la selección, el cursor y el foco se
        perdían con el widget. Cualquier otra diferencia reconstruye, como
        siempre."""
        previo, vivo, partes = self._last, self._editor, self._editor_en_sitio
        if previo is None or vivo is None or partes is None:
            return False
        if previo.editor is None or snapshot.editor is None:
            return False
        try:
            texto_vivo = vivo.toPlainText()
        except RuntimeError:
            return False
        if snapshot.editor.contenido != texto_vivo:
            return False           # contenido de otra fuente: se reconstruye
        normalizado = replace_snapshot(
            snapshot,
            ocupado=previo.ocupado,
            editor=replace_editor(
                snapshot.editor,
                contenido=previo.editor.contenido,
                ocupado=previo.editor.ocupado,
                aviso=previo.editor.aviso,
                expira_pronto=previo.editor.expira_pronto,
            ),
        )
        if normalizado != previo:
            return False
        e = snapshot.editor
        card, lay = partes["card"], partes["layout"]
        expiry = partes["expiry"]
        expiry.setText(_HIDE_SOON if e.expira_pronto else _HIDE_LINE)
        _marcar_pronto(expiry, e.expira_pronto)
        banner = partes.get("banner")
        if banner is not None and (not e.aviso or previo.editor.aviso != e.aviso):
            lay.removeWidget(banner)
            _scrub_widget(banner)
            banner.setParent(None)
            banner.deleteLater()
            partes["banner"] = None
            banner = None
        if e.aviso and banner is None:
            nuevo = make_banner(e.aviso)
            lay.insertWidget(partes["indice_banner"], nuevo)
            partes["banner"] = nuevo
        card.setEnabled(not e.ocupado)
        # Un aviso no debe devolver el foco al editor si el usuario ya está sobre
        # Cancelar u otro control. Qt gestiona la salida de un control que
        # se deshabilita; no robamos ese foco al volver a habilitarlo.
        self._last = snapshot
        self._last_estado = snapshot.estado
        return True

    # ------------------------------------------------------------------
    # Paginación: cola de la columna y render incremental
    # ------------------------------------------------------------------

    def _agregar_cola(self, snapshot: MemorySnapshot) -> None:
        """Cola de la columna: bloque «Cargar más» (si procede) y el resorte."""
        bloque, boton = bloque_cargar_mas(
            snapshot.paginacion, sustantivo="recuerdos",
            on_click=self.load_more_requested, texto_final=_ALL_LOADED,
        )
        self._paginacion_widget = bloque
        if bloque is not None:
            self._col.addWidget(bloque)
        if boton is not None:
            self._built["cargar_mas"] = boton
        self._col.addStretch(1)

    def _quitar_cola(self) -> bool:
        """Retira el resorte final y el bloque de paginación (con scrub).
        Devuelve si el control «Cargar más» tenía el foco."""
        tenia_foco = False
        n = self._col.count()
        ultimo = self._col.itemAt(n - 1) if n else None
        if ultimo is not None and ultimo.spacerItem() is not None:
            self._col.removeItem(ultimo)
        bloque = self._paginacion_widget
        if bloque is not None:
            fw = self.focusWidget()
            tenia_foco = fw is not None and (
                fw is bloque or bloque.isAncestorOf(fw)
            )
            _scrub_widget(bloque)
            self._col.removeWidget(bloque)
            bloque.setParent(None)
            bloque.deleteLater()
            self._paginacion_widget = None
        self._built.pop("cargar_mas", None)
        return tenia_foco

    def _puede_anexar(self, snapshot: MemorySnapshot) -> bool:
        """True si el snapshot nuevo es el anterior MÁS filas al final (misma
        superficie en reposo, mismo prefijo por grupo): entonces basta anexar.
        Cualquier otra diferencia (estado, aviso, contexto, detalle, filas
        cambiadas o retiradas) reconstruye todo, como siempre."""
        previo = self._last
        if previo is None or not self._group_cards:
            return False
        if not previo.grupos or not snapshot.grupos:
            return False
        if snapshot.estado is not MemoryState.READY:
            return False
        if previo.estado is not MemoryState.READY:
            return False
        if (snapshot.aviso, snapshot.contexto) != (previo.aviso, previo.contexto):
            return False
        if any(
            x is not None for x in (
                snapshot.detalle, snapshot.acceso, snapshot.editor,
                snapshot.confirmacion, snapshot.olvido,
            )
        ):
            return False
        if len(snapshot.grupos) < len(previo.grupos):
            return False
        ultimo = len(previo.grupos) - 1
        for i, viejo in enumerate(previo.grupos):
            nuevo = snapshot.grupos[i]
            if nuevo.categoria != viejo.categoria:
                return False
            if viejo.categoria not in self._group_cards:
                return False
            if i < ultimo and nuevo.filas != viejo.filas:
                return False
            if i == ultimo and nuevo.filas[: len(viejo.filas)] != viejo.filas:
                return False
        return True

    def _render_incremental(self, snapshot: MemorySnapshot) -> None:
        """Render INCREMENTAL (paginación): conserva las filas ya construidas,
        anexa solo las nuevas, actualiza los totales de los títulos y
        reconstruye la cola. Coste ∝ página, no ∝ filas cargadas."""
        previo = self._last
        self._last = snapshot
        tenia_foco = self._quitar_cola()
        ultimo = len(previo.grupos) - 1
        viejo = previo.grupos[ultimo]
        nuevo = snapshot.grupos[ultimo]
        card = self._group_cards[viejo.categoria]
        nuevos: list[QPushButton] = []
        if len(nuevo.filas) > len(viejo.filas):
            tramo = card.tramo()  # la página nueva, en su propio tramo
            for fila in nuevo.filas[len(viejo.filas):]:
                tramo.addWidget(_separator())
                holder = self._row(fila)
                tramo.addWidget(holder)
                nuevos.extend(self._acciones_de(holder))
        for group in snapshot.grupos[: ultimo + 1]:
            titulo = self._group_titles.get(group.categoria)
            if titulo is not None:
                titulo.setText(_titulo_grupo(group))
        for group in snapshot.grupos[ultimo + 1:]:
            card_nueva = self._group_card(group, snapshot)
            self._col.addWidget(card_nueva)
            nuevos.extend(self._acciones_de(card_nueva))
        # Solo las acciones de la página nueva: el coste sigue siendo ∝ página.
        self._igualar_acciones(nuevos)
        self._agregar_cola(snapshot)
        if tenia_foco and not snapshot.foco:
            boton = self._built.get("cargar_mas")
            if boton is not None:
                boton.setFocus()
        self._apply_focus(snapshot)
        self._last_estado = snapshot.estado

    def _apply_focus(self, snapshot: MemorySnapshot) -> None:
        """Restauración de foco vinculante: transiciones de estado primero
        (acceso→«Sí, muéstralo»; revelado→detalle; editor→editor;
        confirmación→«Sí»), y después la pista segura del snapshot
        (fila/grupo, con caída al encabezado)."""
        nuevo = snapshot.estado is not self._last_estado
        target: QWidget | None = None
        por_pista = False
        if snapshot.estado is MemoryState.ACCESS_PROMPT and nuevo:
            target = self._built.get("acceso_si")
        elif snapshot.estado is MemoryState.EDITING and nuevo:
            target = self._editor
        elif snapshot.estado is MemoryState.PENDING_CONFIRMATION and nuevo:
            target = self._built.get("confirm_si")
        elif snapshot.estado is MemoryState.REVEALED and nuevo:
            target = self._built.get("detalle")
        elif snapshot.foco:
            por_pista = True
            kind, _, valor = snapshot.foco.partition(":")
            if kind == "fila":
                target = next(
                    (
                        w for w in self.findChildren(_MemoryRow)
                        if w.property("memoria_fila") == valor
                    ),
                    None,
                )
            elif kind == "grupo":
                # Título del grupo; si desapareció, encabezado «Memoria».
                target = (
                    self._group_titles.get(valor)
                    or self._built.get("encabezado")
                )
            elif kind == "cargar_mas":
                # «Cargar más» (cargando o tras un fallo de página); si ya no
                # hay más páginas, la última fila cargada.
                filas = self.findChildren(_MemoryRow)
                target = self._built.get("cargar_mas") or (
                    filas[-1] if filas else None
                )
        if target is not None:
            target.setFocus()
            # Re-afirmado tras el ciclo de eventos: la destrucción diferida de
            # los widgets viejos no roba el foco (patrón sellado en C7).
            QTimer.singleShot(0, _make_safe_focus(target))
            if por_pista:
                # Una pista (paginación, olvido) puede apuntar muy abajo en
                # una lista larga: devolver el foco no sirve si el destino
                # queda fuera de la ventana. Ahora y tras asentarse el layout
                # (las filas recién anexadas aún no tienen geometría).
                asegurar_visible_tras_asentar(target)

    # ------------------------------------------------------------------
    # Composición
    # ------------------------------------------------------------------

    def _render_header(self, snapshot: MemorySnapshot) -> None:
        titulo = QLabel("Memoria")
        titulo.setObjectName("display")
        titulo.setFocusPolicy(Qt.FocusPolicy.TabFocus)  # ancla de foco segura
        titulo.setAccessibleName("Memoria")
        self._built["encabezado"] = titulo
        self._col.addWidget(titulo)
        if snapshot.contexto:
            self._col.addWidget(label(snapshot.contexto, "contextLine"))
        self._col.addSpacing(8)

    def _center_block(self, block: QWidget) -> None:
        # «Centrado» ÓPTICO solo en vertical: el eje horizontal es el de la
        # columna (un solo eje por superficie, como Hoy y Recordatorios).
        self._col.addStretch(2)
        self._col.addWidget(block)
        self._col.addStretch(3)

    def _empty_block(self) -> QWidget:
        block = QWidget()
        lay = QVBoxLayout(block)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)
        ember = EmberIndicator(diameter=32)
        ember.set_state("serena")
        lay.addWidget(ember, 0, Qt.AlignmentFlag.AlignLeft)
        primary = label(_EMPTY_PRIMARY, "emptyBody", wrap=False)
        primary.setAlignment(Qt.AlignmentFlag.AlignLeft)
        lay.addWidget(primary)
        secondary = label(_EMPTY_SECONDARY, "meta", wrap=False)
        secondary.setAlignment(Qt.AlignmentFlag.AlignLeft)
        lay.addWidget(secondary)
        return block

    def _loading_block(self) -> QWidget:
        block = QWidget()
        lay = QVBoxLayout(block)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)
        ember = EmberIndicator(diameter=24)
        ember.set_state("pensando")
        lay.addWidget(ember, 0, Qt.AlignmentFlag.AlignLeft)
        msg = label(_LOADING, "meta", wrap=False)
        msg.setAlignment(Qt.AlignmentFlag.AlignLeft)
        lay.addWidget(msg)
        return block

    def _protected_block(self) -> QWidget:
        block = QWidget()
        lay = QVBoxLayout(block)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)
        escudo = QLabel()
        escudo.setPixmap(make_icon("protegido", _SHIELD, 32).pixmap(32, 32))
        lay.addWidget(escudo, 0, Qt.AlignmentFlag.AlignLeft)
        primary = label(_PROTECTED_TITLE, "emptyBody", wrap=False)
        primary.setAlignment(Qt.AlignmentFlag.AlignLeft)
        lay.addWidget(primary)
        secondary = label(_PROTECTED_SECONDARY, "meta", wrap=False)
        secondary.setAlignment(Qt.AlignmentFlag.AlignLeft)
        lay.addWidget(secondary)
        return block

    def _group_card(self, group, snapshot: MemorySnapshot) -> QWidget:  # noqa: ANN001
        card = Card()
        self._rellenar(card, self._ancho_ventana())
        # Título propio (misma composición que add_title) para poder anclar el
        # foco tras un olvido; accesible solo con la categoría (sin contenido).
        # Conteo REAL de la categoría (no solo las filas cargadas).
        title = QLabel(_titulo_grupo(group))
        # UI-4-A · rol PROPIO en vez del `cardTitle` compartido: ese lo usan
        # también Hoy, Recordatorios, Estado y Conversación, y tocarlo movería
        # capturas ajenas. Aquí el título encabeza una sección de la lista, no
        # rotula una tarjeta suelta.
        title.setObjectName("memoryGroupTitle")
        title.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        title.setAccessibleName(group.categoria)
        card.body().addWidget(title)
        card.body().addSpacing(4)
        self._group_titles[group.categoria] = title
        self._group_cards[group.categoria] = card
        # Las filas de la primera página van en UN tramo; cada «Cargar más»
        # añade su propio tramo (`_render_incremental`): relayout ∝ página.
        tramo = card.tramo()
        for i, fila in enumerate(group.filas):
            if i:
                tramo.addWidget(_separator())
            tramo.addWidget(self._row(fila))
            if fila.revelado and snapshot.detalle is not None and (
                snapshot.estado in (
                    MemoryState.REVEALED, MemoryState.FORGET_PROMPT
                )
            ):
                tramo.addWidget(self._detail(snapshot))
                if snapshot.olvido is not None:
                    tramo.addWidget(self._forget_card(snapshot))
        return card

    def _acciones_de(self, raiz: QWidget) -> list[QPushButton]:
        return [b for b in raiz.findChildren(QPushButton)
                if b.property("accion_fila")]

    def _igualar_acciones(self, botones: list[QPushButton]) -> None:
        """Un solo ancho de acción para toda la lista.

        Con el ancho natural de cada rótulo, «Ver» y «Mostrar» dejaban la
        fecha y el botón en dos columnas distintas dentro de la misma lista.
        Se mide preguntándole a un botón REAL por sus dos rótulos —así vale
        igual a 100, 125 y 150 %, y con la fuente que resuelva el sistema—, y
        se mide una sola vez por render: un botón todavía sin padre devuelve
        un hint más corto que el definitivo, así que esto corre cuando las
        tarjetas ya están puestas."""
        if not botones:
            return
        if self._ancho_accion is None:
            sonda = botones[0]
            original = sonda.text()
            anchos = [64]
            for texto in (_VER, _MOSTRAR):
                sonda.setText(texto)
                anchos.append(sonda.sizeHint().width())
            sonda.setText(original)
            self._ancho_accion = max(anchos)
        for boton in botones:
            boton.setMinimumWidth(self._ancho_accion)

    def _row(self, fila) -> QWidget:  # noqa: ANN001
        mid = fila.candidate.memory_id
        holder = _MemoryRow(
            mid, lambda m=mid: self.reveal_requested.emit(m),
            revelado=fila.revelado,
        )
        row = QHBoxLayout(holder)
        row.setContentsMargins(
            _FILA_RELLENO, _FILA_RELLENO, _FILA_RELLENO, _FILA_RELLENO
        )
        row.setSpacing(_FILA_ESPACIO)

        if fila.protegido:
            escudo = QLabel()
            escudo.setPixmap(
                make_icon("protegido", _SHIELD, _ESCUDO_PX)
                .pixmap(_ESCUDO_PX, _ESCUDO_PX)
            )
            # Tamaño fijo: así el hueco reservado de las filas sin escudo mide
            # EXACTAMENTE lo mismo y las dos empiezan en la misma x.
            escudo.setFixedSize(_ESCUDO_PX, _ESCUDO_PX)
            row.addWidget(escudo, 0, Qt.AlignmentFlag.AlignVCenter)
        else:
            # El hueco del escudo, reservado sin gastar un widget. Es un
            # ESPACIADOR y no un margen del texto a propósito: así las dos
            # filas tienen el mismo número de elementos y el mismo número de
            # huecos, y el píxel suelto del reparto cae en el mismo sitio. Con
            # un margen quedaban a un píxel la una de la otra.
            row.addSpacing(_ESCUDO_PX + _FILA_ESPACIO)

        col = QVBoxLayout()
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(2)
        if fila.protegido:
            body = label(fila.nivel, "body", wrap=False)
            # Accesibilidad segura: SOLO el velo, jamás contenido.
            holder.setAccessibleName(fila.nivel)
            holder.setAccessibleDescription(
                f"{fila.nivel}, guardado el {fila.fecha}"
            )
        else:
            body = ElidedLine(fila.etiqueta, "body", allow_tooltip=False)
            holder.setAccessibleName("Recuerdo cotidiano")
            holder.setAccessibleDescription(fila.etiqueta)
        col.addWidget(body)
        # La categoría ya está en el título de la tarjeta que agrupa la fila:
        # repetirla debajo de cada recuerdo era señal duplicada. La meta queda
        # para lo que SÍ aporta: la línea de revisión, cuando existe.
        if fila.revision_line:
            col.addWidget(ElidedLine(fila.revision_line, "meta"))
        row.addLayout(col, 1)

        fecha = label(fila.fecha, "meta", wrap=False)
        row.addWidget(fecha, 0, Qt.AlignmentFlag.AlignVCenter)
        accion = QPushButton(_MOSTRAR if fila.protegido else _VER)
        accion.setObjectName("ghost")
        accion.setMinimumHeight(metricas.OBJETIVO_MINIMO)
        accion.setProperty("accion_fila", True)   # para igualarlas después
        accion.setCursor(Qt.CursorShape.PointingHandCursor)
        accion.clicked.connect(lambda _=False, m=mid: self.reveal_requested.emit(m))
        row.addWidget(accion, 0, Qt.AlignmentFlag.AlignVCenter)
        return holder

    def _detail(self, snapshot: MemorySnapshot) -> QWidget:
        d = snapshot.detalle
        frame = QFrame()
        frame.setObjectName("memoryDetail")
        # Foco al revelar + anuncio accesible SIN contenido («Recuerdo
        # mostrado»); el lector lee el texto visible directamente.
        frame.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        frame.setAccessibleName("Recuerdo mostrado")
        self._built["detalle"] = frame
        lay = QVBoxLayout(frame)
        lay.setContentsMargins(12, 10, 12, 10)
        lay.setSpacing(8)
        lay.addWidget(label(d.encabezado, "meta", wrap=False))
        contenido = QLabel(d.contenido)
        # UI-4-B · se lee como el hilo (HILO_PX) y no pasa de la medida de
        # lectura: a 1920 tiraba líneas de ~900 px. Rol propio, no `body`.
        contenido.setObjectName("memoryDetailBody")
        contenido.setWordWrap(True)
        contenido.setTextFormat(Qt.TextFormat.PlainText)
        contenido.setMaximumWidth(_LECTURA_MAX)
        # Solo lectura REAL: sin selección ni copia; el lector de pantalla lee
        # el texto visible (revelación autorizada) sin duplicarlo en
        # propiedades accesibles.
        contenido.setTextInteractionFlags(
            Qt.TextInteractionFlag.NoTextInteraction
        )
        lay.addWidget(contenido)
        self._detalle_cuerpo = contenido
        if d.revision_line:
            lay.addWidget(label(d.revision_line, "meta", wrap=False))
        lay.addWidget(_aviso_ocultacion(d.expira_pronto))
        # UI-4-B · Corregir y Olvidar a la izquierda, Ocultar a la derecha:
        # se distinguen por posición, no por color. Rótulos, señales y orden
        # de tabulación (el de layout) no cambian.
        botones = QHBoxLayout()
        botones.setSpacing(8)
        corregir = QPushButton("Corregir")
        corregir.setObjectName("ghost")
        corregir.clicked.connect(self.begin_correction_requested)
        olvidar = QPushButton("Olvidar")
        olvidar.setObjectName("plain")
        olvidar.clicked.connect(self.begin_forget_requested)
        ocultar = QPushButton("Ocultar")
        ocultar.setObjectName("plain")
        ocultar.clicked.connect(self.hide_detail_requested)
        for b in (corregir, olvidar, ocultar):
            b.setMinimumHeight(metricas.OBJETIVO_MINIMO)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
        botones.addWidget(corregir)
        botones.addWidget(olvidar)
        botones.addStretch(1)
        botones.addWidget(ocultar)
        lay.addLayout(botones)
        return frame

    def _access_card(self, snapshot: MemorySnapshot) -> QWidget:
        card = QFrame()
        card.setObjectName("confirmCard")
        self._acotar_confirmacion(card)
        lay = QVBoxLayout(card)
        lay.setContentsMargins(24, 20, 24, 20)
        lay.setSpacing(8)
        title_row = QHBoxLayout()
        title_row.setSpacing(8)
        escudo = QLabel()
        escudo.setPixmap(make_icon("protegido", _SHIELD, 18).pixmap(18, 18))
        title_row.addWidget(escudo)
        title = QLabel("CONFIRMACIÓN")
        title.setObjectName("cardTitle")
        title_row.addWidget(title)
        title_row.addStretch(1)
        lay.addLayout(title_row)
        lay.addWidget(label(_ACCESS_QUESTION, "body"))
        lay.addWidget(label(_ACCESS_NOTE, "meta"))
        if snapshot.acceso.procesando:
            lay.addWidget(label("Procesando…", "meta"))
        si = QPushButton("Sí, muéstralo")
        si.setObjectName("primary")
        si.clicked.connect(self.confirm_access_requested)
        self._built["acceso_si"] = si
        no = QPushButton("No")
        no.setObjectName("ghost")
        no.clicked.connect(self.cancel_access_requested)
        for b in (si, no):
            b.setEnabled(not snapshot.acceso.procesando)
            b.setMinimumHeight(metricas.OBJETIVO_MINIMO)
            b.setMinimumWidth(64)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
        lay.addWidget(_acciones_fluidas([si, no]))
        return card

    def _editor_card(self, snapshot: MemorySnapshot) -> QWidget:
        e = snapshot.editor
        card = QFrame()
        card.setObjectName("card")
        # UI-4-B · la tarjeta del editor mide lo que se lee: la medida del
        # hilo. Reaplicada en `_aplicar_metricas`.
        card.setMaximumWidth(_LECTURA_MAX)
        self._editor_card_vivo = card
        lay = QVBoxLayout(card)
        lay.setContentsMargins(24, 20, 24, 20)
        lay.setSpacing(8)
        title = QLabel("CORREGIR RECUERDO")
        title.setObjectName("cardTitle")
        lay.addWidget(title)
        editor = _MemoryEditor(
            e.contenido,
            on_preview=self._emit_preview,
            on_cancel=self.cancel_editor_requested.emit,
        )
        editor.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._editor = editor
        lay.addWidget(editor)
        # UI-4-B · el contador solo aparece cerca del tope: que se lea.
        contador = label("", "memoryCounter", wrap=False)

        def _update_counter() -> None:
            n = len(editor.toPlainText())
            contador.setText(f"{n}/2000" if n >= 1800 else "")
            # Borrador VIVO hacia el controlador (síncrono): un re-render del
            # vigilante jamás borra lo escrito.
            self.draft_changed.emit(editor.toPlainText())

        editor.textChanged.connect(_update_counter)
        _update_counter()
        lay.addWidget(contador)
        # La MISMA concesión del detalle gobierna el editor (no se renueva).
        expiry = _aviso_ocultacion(e.expira_pronto)
        lay.addWidget(expiry)
        indice_banner = lay.count()
        banner = None
        if e.aviso:
            banner = make_banner(e.aviso)
            lay.addWidget(banner)
        preview = QPushButton("Vista previa")
        preview.setObjectName("primary")
        preview.clicked.connect(self._emit_preview)
        cancelar = QPushButton("Cancelar")
        cancelar.setObjectName("plain")
        cancelar.clicked.connect(self.cancel_editor_requested)
        for b in (preview, cancelar):
            b.setMinimumHeight(metricas.OBJETIVO_MINIMO)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
        lay.addWidget(_acciones_fluidas([preview, cancelar]))
        # Lo que hace falta para reflejar OTRO estado sin reconstruir.
        self._editor_en_sitio = {
            "card": card, "layout": lay, "expiry": expiry,
            "banner": banner, "indice_banner": indice_banner,
        }
        # Ocupado: TODOS los controles deshabilitados (sin doble envío).
        card.setEnabled(not e.ocupado)
        if not e.ocupado:
            editor.setFocus()
        return card

    def _emit_preview(self) -> None:
        if self._editor is not None:
            self.preview_requested.emit(self._editor.toPlainText())

    def _confirm_card(self, snapshot: MemorySnapshot) -> QWidget:
        c = snapshot.confirmacion
        card = QFrame()
        card.setObjectName("confirmCard")
        self._acotar_confirmacion(card)
        lay = QVBoxLayout(card)
        lay.setContentsMargins(24, 20, 24, 20)
        lay.setSpacing(8)
        title = QLabel("CONFIRMACIÓN")
        title.setObjectName("cardTitle")
        lay.addWidget(title)
        for line in c.lineas:
            if line.strip().startswith("«"):
                lay.addWidget(sub_surface(line))
            else:
                lay.addWidget(label(line, "body"))
        if c.reforzada:
            lay.addWidget(
                label("Es un dato sensible: confírmalo una vez más.", "meta")
            )
        # La vista previa contiene contenido: muestra la MISMA concesión.
        lay.addWidget(_aviso_ocultacion(c.expira_pronto))
        if c.procesando:
            lay.addWidget(label("Procesando…", "meta"))
        si = QPushButton("Sí")
        si.setObjectName("primary")
        si.clicked.connect(self.confirm_requested)
        self._built["confirm_si"] = si
        no = QPushButton("No")
        no.setObjectName("ghost")
        no.clicked.connect(self.reject_requested)
        cancela = QPushButton("Cancela")
        cancela.setObjectName("plain")
        # «Cancela» ≠ «No»: cancelación explícita SIN exclusión de 90 días.
        cancela.clicked.connect(self.cancel_correction_requested)
        for b in (si, no, cancela):
            b.setEnabled(c.puede_confirmar)
            b.setMinimumHeight(metricas.OBJETIVO_MINIMO)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
        si.setMinimumWidth(64)
        no.setMinimumWidth(64)
        lay.addWidget(_acciones_fluidas([si, no, cancela]))
        return card

    def _forget_card(self, snapshot: MemorySnapshot) -> QWidget:
        card = QFrame()
        # UI-4-B · se reconoce antes de leer el botón: filete danger. Rol
        # propio; texto, nota de respaldos y el único botón danger, intactos.
        card.setObjectName("memoryForgetCard")
        self._acotar_confirmacion(card)
        lay = QVBoxLayout(card)
        lay.setContentsMargins(24, 20, 24, 20)
        lay.setSpacing(8)
        title = QLabel(_FORGET_TITLE)
        title.setObjectName("cardTitle")
        lay.addWidget(title)
        lay.addWidget(label(_FORGET_LEAD, "body"))
        lay.addWidget(label(_FORGET_BODY, "body"))
        lay.addWidget(label(_FORGET_NOTE, "meta"))
        if snapshot.olvido.procesando:
            lay.addWidget(label("Procesando…", "meta"))
        si = QPushButton("Sí, olvídalo")
        si.setObjectName("forgetDanger")  # el ÚNICO danger de ASUNA
        si.clicked.connect(self.confirm_forget_requested)
        no = QPushButton("No")
        no.setObjectName("ghost")
        no.clicked.connect(self.cancel_forget_requested)
        for b in (si, no):
            b.setEnabled(not snapshot.olvido.procesando)
            b.setMinimumHeight(metricas.OBJETIVO_MINIMO)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
        si.setMinimumWidth(96)
        no.setMinimumWidth(64)
        lay.addWidget(_acciones_fluidas([si, no]))
        return card

    def _acotar_confirmacion(self, card: QWidget) -> None:
        """UI-4-B · la medida de las tarjetas de confirmación es la de
        Conversación: `metricas.ancho_confirmacion`. Reaplicada al
        redimensionar."""
        card.setMaximumWidth(metricas.ancho_confirmacion(self._ancho_ventana()))
        self._tarjetas_confirmacion.append(card)


def replace_snapshot(snapshot: MemorySnapshot, **cambios) -> MemorySnapshot:  # noqa: ANN003
    from dataclasses import replace

    return replace(snapshot, **cambios)


def replace_editor(editor, **cambios):  # noqa: ANN001, ANN003, ANN201
    from dataclasses import replace

    return replace(editor, **cambios)


def _aviso_ocultacion(pronto: bool) -> QLabel:
    """UI-4-B · el aviso de ocultación: mismo texto de siempre; cuando quedan
    segundos se pinta en ámbar (regla `memoryExpiry[pronto="true"]`)."""
    etiqueta = label(_HIDE_SOON if pronto else _HIDE_LINE, "memoryExpiry",
                     wrap=False)
    _marcar_pronto(etiqueta, pronto)
    return etiqueta


def _marcar_pronto(etiqueta: QLabel, pronto: bool) -> None:
    etiqueta.setProperty("pronto", "true" if pronto else "false")
    estilo = etiqueta.style()
    estilo.unpolish(etiqueta)
    estilo.polish(etiqueta)


def _acciones_fluidas(botones: list[QPushButton]) -> QWidget:
    """UI-4-B · los botones de una tarjeta en fila FLUIDA: si no caben, bajan
    de línea en vez de salirse u ocultarse. Mismo orden que antes."""
    return fila_fluida(botones, espacio_h=8, espacio_v=8)


def _titulo_grupo(group) -> str:  # noqa: ANN001
    return f"{group.categoria.upper()} · {max(group.total, len(group.filas))}"


def _separator() -> QWidget:
    """Filete entre filas. UI-4-A: por hoja de estilo con el token `line`, no
    con un `rgba` escrito a mano que duplicaba —mal— un color que ya existe.
    `WA_StyledBackground` porque un QWidget llano no pinta fondo del QSS."""
    line = QWidget()
    line.setObjectName("memoryRowSep")
    line.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
    line.setFixedHeight(1)
    return line
