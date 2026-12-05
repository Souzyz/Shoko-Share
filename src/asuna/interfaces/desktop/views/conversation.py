"""Vista «Conversación» (C6.3): totalmente DIRIGIDA por `ConversationSnapshot`.

No consume `PresentationFacade`, SQLite, servicios ni proveedores: solo muestra
snapshots inmutables y emite intenciones (señales Qt). El `ConversationController`
posee la sesión activa, la concurrencia, las `PendingActionRef`, la persistencia
y los estados. La tarjeta de confirmación consume `ConfirmationView` (jamás
`ConfirmCardDTO` ni referencias). Entrada, usuario y tarjetas son PlainText.
Las respuestas admiten Markdown sin HTML ni recursos externos, y fórmulas
matemáticas dibujadas localmente; las fuentes web tienen enlaces públicos separados. El campo es PERSISTENTE (un
render por evento no borra el borrador).
"""

from __future__ import annotations

import re
from html import escape

from PySide6.QtCore import QEvent, QMimeData, QSize, Qt, QTimer, Signal, QUrl
from PySide6.QtGui import (
    QFont,
    QDesktopServices,
    QFontMetrics,
    QTextCursor,
    QTextDocument,
    QTextOption,
)
from PySide6.QtWidgets import (
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QTextEdit,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from asuna.identidad import NOMBRE_PERSONAJE
from asuna.web.models import public_url, split_sources
from asuna.interfaces.desktop.views.chat_format import DocumentoSeguro, poblar
from asuna.interfaces.desktop.views.chat_math import selection_text
from asuna.interfaces.desktop.controllers.conversation import (
    ConversationSnapshot,
    ConversationState,
)
from asuna.interfaces.desktop.icons import make_icon
from asuna.interfaces.desktop.theme import HILO_PX, TOKENS
from asuna.interfaces.desktop.widgets import metricas
from asuna.interfaces.desktop.widgets.cards import (
    ProviderChip,
    make_banner,
    sub_surface,
)
from asuna.interfaces.desktop.widgets.composicion import limpiar
from asuna.interfaces.desktop.widgets.ember import EmberIndicator

_META_DOT = "#A99FA8"       # punto gris de «No guardado» (= text_meta)
_NEW_ICON = "#A99FA8"       # icono «Nueva conversación» (= text_secondary)

THREAD_MAX = 760
# Historical checkpoint imports retain this width for compact measurements;
# sessions are now explicitly opened by the user at every window width.
SESSIONS_HIDE_BELOW = 1000
_AUTOSCROLL_MARGIN = 48
_BUBBLE_MAX = 592          # ancho máximo absoluto de una burbuja del usuario
_BUBBLE_PAD = 16           # relleno lateral de la burbuja del usuario
_BUBBLE_PAD_V = 12         # y el vertical: la dirección A la quiere respirada
_BUBBLE_RATIO = 0.82       # parte de la columna que puede ocupar
_HEBRA_SANGRIA = 14        # sangría del turno de Shoko, tras su hebra
_PRESENCE_WIDTH = 360      # bloque de presencia del estado vacío
_CONFIRM_MAX = 640         # tarjeta de confirmación (máximo)
_OFFLINE_BANNER = "No puedo conectar con el proveedor; ahora mismo no puedo conversar."
_UNAVAILABLE_BANNER = "El proveedor no está disponible ahora mismo."


def should_autoscroll(at_bottom: bool, session_changed: bool) -> bool:
    """Autoscroll SOLO si el usuario ya estaba cerca del fondo o si cambió de
    sesión (empezar al final). Si está leyendo arriba, un render no lo arrastra."""
    return at_bottom or session_changed


def _plain(text: str, name: str) -> QLabel:
    """Rótulo de una línea o de párrafo corto. El nombre es OBLIGATORIO: tenía
    `threadBody` por defecto, que ya es de `CuerpoDeTurno`, y un rótulo creado
    sin nombre se habría colado entre los cuerpos del hilo."""
    lbl = QLabel(text)
    lbl.setObjectName(name)
    lbl.setWordWrap(True)
    lbl.setTextFormat(Qt.TextFormat.PlainText)  # nunca HTML/Markdown ni enlaces
    # Selección/copia MANUAL permitida; jamás copia automática.
    lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    return lbl


def _open_source(url: str) -> None:
    checked = public_url(url)
    if checked is not None:
        QDesktopServices.openUrl(QUrl(checked))


class WebSourceLabel(QLabel):
    """One explicit source action, reachable with Tab and Enter/Space."""
    def __init__(self, title: str, url: str):
        super().__init__()
        self._url = url
        self.setObjectName("webSource")
        self.setWordWrap(True)
        self.setMinimumWidth(1)
        self.setTextFormat(Qt.TextFormat.RichText)
        # Wrap very long hostnames/titles in the painted label; URL and
        # accessible name stay intact, with the complete destination on hover.
        painted = re.sub(r"\S{25,}", lambda m: "\u200b".join(m[0][i:i+24] for i in range(0, len(m[0]), 24)), title)
        self.setText(f'<a style="color:{TOKENS["ember"]}" href="{escape(url, quote=True)}">{escape(painted)}</a>')
        self.setToolTip(url)
        self.setAccessibleName(f"Abrir fuente: {title}")
        self.setTextInteractionFlags(Qt.TextInteractionFlag.TextBrowserInteraction)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setOpenExternalLinks(False)
        self.linkActivated.connect(_open_source)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
            if not event.isAutoRepeat():
                _open_source(self._url)
            event.accept()
            return
        super().keyPressEvent(event)


class CuerpoDeTurno(QTextEdit):
    """El texto de un turno.

    Es un `QTextEdit` de solo lectura y no un `QLabel` por una razón concreta:
    un `QLabel` no sabe partir una cadena sin espacios —una URL, un hash— y la
    RECORTA en silencio, con el alto perfectamente correcto, así que ni
    siquiera se nota. Aquí el modo de ajuste es `WrapAtWordBoundaryOrAnywhere`:
    parte por palabra cuando hay palabra, y por donde sea cuando no la hay.

    **Tres cosas distintas, y conviene no confundirlas** (la revisión encontró
    justo esa confusión):

    - el DATO, lo que llegó: `text()`. Se conserva carácter a carácter, sin
      añadirle nada invisible, sin saltos artificiales, sin HTML ni enlaces;
    - la REPRESENTACIÓN que Qt pinta: `representacion_pintada()`. NO es igual
      al dato, y está medido: `toPlainText()` devuelve el espacio duro como
      espacio normal, y un salto de línea —venga como `\\r\\n`, `\\r` o `\\n`—
      se guarda como separador de párrafo y vuelve como `\\n`. Es la que mide
      el ancho natural de la burbuja, porque es la que ocupa sitio;
    - la COPIA que se lleval usuario: en texto sin formato se reconstruye del DATO;
      en respuestas con formato copia el texto VISIBLE (sin Markdown) y la
      notación TeX original de los objetos matemáticos seleccionados.
      Siempre text/plain, nunca text/html. El original no se reescribe.

    De campo de edición no tiene nada: solo lectura, sin marco, sin barras
    —tampoco horizontal: el problema no se esconde detrás de una— y fuera del
    orden de tabulación, con foco al hacer clic para poder seleccionar.
    """

    # Lo que Qt convierte en un salto de párrafo. Medido con el propio
    # `setPlainText`: dentro del bloque conserva cada carácter tal cual —el
    # espacio duro sigue siendo espacio duro—, así que la correspondencia
    # entre el documento y el dato es de uno a uno salvo en estos cortes.
    _SALTOS = re.compile("\r\n|\r|\n|\u2029")

    def __init__(self, texto: str, parent: QWidget | None = None, *, formato: bool = False) -> None:
        super().__init__(parent)
        self._original = ""
        self._lineas: list[tuple[int, int]] = [(0, 0)]
        self._fiel = True
        self._medidor: QTextDocument | None = None
        self.setObjectName("threadBody")
        self.setReadOnly(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        opciones = QTextOption()
        opciones.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self.setWordWrapMode(opciones.wrapMode())
        self.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.viewport().setAutoFillBackground(False)
        self.setDocument(DocumentoSeguro(self))
        self.document().setDocumentMargin(0)
        presentation = poblar(self.document(), texto, formato)
        self.document().setDefaultTextOption(opciones)
        self._original = texto
        self._lineas = self._tramos(texto)
        self._fiel = not formato and self._comprobar_correspondencia()
        # Que no imponga un mínimo: si el sitio se estrecha, se parte más, no
        # empuja a la columna fuera de la pantalla.
        self.setMinimumWidth(1)
        # El alto lo pide el layout ANTES de repartir, no se corrige después.
        # Corrigiéndolo después —en el `resizeEvent`— el hilo ya se había
        # desplazado al final con el alto viejo y el último turno quedaba
        # cortado por abajo.
        politica = QSizePolicy(QSizePolicy.Policy.Preferred,
                               QSizePolicy.Policy.Minimum)
        politica.setHeightForWidth(True)
        self.setSizePolicy(politica)
        # Documento aparte SOLO para medir: preguntarle el alto al que se está
        # pintando obligaría a moverle el ancho, y eso es rehacer su
        # distribución en mitad de un cálculo de layout.
        self._medidor = DocumentoSeguro(self)
        self._medidor.setDocumentMargin(0)
        self._medidor.setDefaultTextOption(opciones)
        poblar(self._medidor, texto, formato, presentation=presentation)
        self._medidor.setDefaultTextOption(opciones)
        self._sincronizar_fuente()
        if formato:
            self.setAccessibleDescription(selection_text(self.document(), 0, self.document().characterCount()-1))

    def text(self) -> str:
        """El DATO, tal y como llegó. Como el `QLabel` al que sustituye, que
        devolvía la cadena que se le dio y no una versión normalizada."""
        return self._original

    def representacion_pintada(self) -> str:
        """Lo que Qt PINTA, que no es el dato: espacio duro por espacio normal
        y los finales de línea unificados. Se declara aparte a propósito, en
        vez de anunciar una identidad que no existe."""
        return self.toPlainText()

    # -- correspondencia entre el documento y el dato ----------------------

    @classmethod
    def _tramos(cls, texto: str) -> list[tuple[int, int]]:
        """Qué trozo del dato ocupa cada bloque del documento."""
        tramos: list[tuple[int, int]] = []
        inicio = 0
        for corte in cls._SALTOS.finditer(texto):
            tramos.append((inicio, corte.start()))
            inicio = corte.end()
        tramos.append((inicio, len(texto)))
        return tramos

    def _comprobar_correspondencia(self) -> bool:
        """¿Cada bloque dice exactamente su trozo del dato, Y cae donde el mapa
        dice que cae? Si algún día Qt transformase algo más, la copia deja de
        reconstruirse del dato y pasa a ser la de Qt: preferible una copia
        normalizada a una desplazada.

        Comprobar solo el TEXTO no basta, y es un fallo que ya se cometió: con
        un emoji el documento es fiel carácter a carácter y los bloques cuadran,
        pero la aritmética de posiciones estaba desplazada. Por eso aquí se
        comprueba la ida y vuelta de las posiciones con la misma conversión que
        usa la copia."""
        doc = self.document()
        if doc.blockCount() != len(self._lineas):
            return False
        bloque = doc.begin()
        for inicio, fin in self._lineas:
            if not bloque.isValid() or bloque.text() != self._original[inicio:fin]:
                return False
            arranque = bloque.position()
            if (self._indice(arranque) != inicio
                    or self._indice(arranque + bloque.length() - 1) != fin):
                return False
            bloque = bloque.next()
        return True

    @staticmethod
    def _en_puntos(texto: str, unidades: int) -> int:
        """Cuántos caracteres de Python son las primeras `unidades` unidades
        UTF-16 de `texto`.

        Qt cuenta las posiciones del documento en unidades UTF-16 y Python en
        puntos de código: un emoji ocupa DOS para Qt y UNO para Python. Sumar
        una a la otra desplazaba la copia un carácter por cada emoji, y el
        último trozo salía vacío. Si la posición cayera en mitad de un par
        subrogado —Qt no las coloca ahí— se toma el carácter entero."""
        if unidades <= 0:
            return 0
        cuenta = 0
        for indice, caracter in enumerate(texto):
            if cuenta >= unidades:
                return indice
            cuenta += 2 if ord(caracter) > 0xFFFF else 1
        return len(texto)

    def _indice(self, posicion: int) -> int:
        """De una posición del documento (UTF-16) al índice del dato."""
        bloque = self.document().findBlock(posicion)
        numero = bloque.blockNumber() if bloque.isValid() else -1
        if not 0 <= numero < len(self._lineas):
            return len(self._original)
        inicio, fin = self._lineas[numero]
        dentro = self._en_puntos(bloque.text(),
                                 max(0, posicion - bloque.position()))
        return min(inicio + dentro, fin)

    def _trozo(self, desde: int, hasta: int) -> str:
        if desde >= hasta:
            return ""
        if not self._fiel:
            return selection_text(self.document(), desde, hasta)
        return self._original[self._indice(desde):self._indice(hasta)]

    def createMimeDataFromSelection(self) -> QMimeData:  # noqa: N802
        """Texto simple: dato exacto; formateado: texto visible y fórmulas TeX.
        En ambos casos solo text/plain, sin transportar HTML en el portapapeles.
        """
        cursor = self.textCursor()
        mime = QMimeData()
        mime.setText(self._trozo(cursor.selectionStart(), cursor.selectionEnd()))
        return mime

    # -- purga ------------------------------------------------------------

    def purgar(self) -> None:
        """Vacía SINCRÓNICAMENTE todas las copias del contenido: el documento
        visible, el de medición y el dato original.

        Esperar a `DeferredDelete` no cumple el contrato de Desktop: entre que
        el hilo suelta el turno y Qt lo destruye hay un tramo en el que el
        objeto sigue vivo y con el texto dentro."""
        self._original = ""
        self._lineas = [(0, 0)]
        self._fiel = True
        self.setAccessibleDescription("")
        self.document().math_objects.clear()
        if self._medidor is not None:
            self._medidor.math_objects.clear()
            self._medidor.setPlainText("")
        super().clear()

    def clear(self) -> None:
        """El único mecanismo de purga de la vista es `_scrub_widget`, y limpia
        llamando a `clear()`. Redefinirlo aquí es lo que evita que cada sitio
        tenga que acordarse de vaciar el medidor y el dato por su cuenta."""
        self.purgar()

    def _sincronizar_fuente(self) -> None:
        # Qt puede mandar un cambio de fuente mientras aún se construye, antes
        # de que exista el medidor.
        medidor = getattr(self, "_medidor", None)
        if medidor is not None and medidor.defaultFont() != self.font():
            medidor.setDefaultFont(self.font())

    def changeEvent(self, event) -> None:  # noqa: ANN001
        super().changeEvent(event)
        if event.type() == QEvent.Type.FontChange:
            # El QSS fija el tamaño al pulir, después de construir.
            self._sincronizar_fuente()
            self.updateGeometry()

    def hasHeightForWidth(self) -> bool:
        return True

    def heightForWidth(self, ancho: int) -> int:
        self._sincronizar_fuente()
        if self._medidor is None:
            return self.fontMetrics().height()
        self._medidor.setTextWidth(max(1, ancho))
        return int(self._medidor.size().height() + 0.5)

    def minimumSizeHint(self) -> QSize:
        """Mínimo de verdad: un píxel de ancho y UNA línea de alto.

        Devolver aquí `heightForWidth(1)` —el alto del texto partido a un
        carácter por línea— parecía coherente y era catastrófico: el layout
        toma ese alto como mínimo del widget, y el hilo pasaba a medir doce mil
        píxeles con cuatro turnos. El alto real lo pide el layout con
        `heightForWidth` del ancho que de verdad reparte."""
        return QSize(1, self.fontMetrics().height())

    def sizeHint(self) -> QSize:
        self._sincronizar_fuente()
        if self._medidor is None:
            return super().sizeHint()
        ideal = int(self._medidor.idealWidth() + 0.5)
        ancho = self.width() if self.width() > 0 else ideal
        return QSize(ideal, self.heightForWidth(ancho))


def _unsaved_note() -> QWidget:
    """Nota «No guardado» con un punto gris de 6px (diferenciación que no depende
    solo del tono del texto)."""
    holder = QWidget()
    row = QHBoxLayout(holder)
    row.setContentsMargins(0, 0, 0, 0)
    row.setSpacing(6)
    dot = QLabel()
    dot.setFixedSize(6, 6)
    dot.setStyleSheet(f"background-color: {_META_DOT}; border-radius: 3px;")
    row.addWidget(dot, 0, Qt.AlignmentFlag.AlignVCenter)
    row.addWidget(_plain("No guardado", "meta"), 0)
    row.addStretch(1)
    return holder


def _split_confirm_lines(lines: tuple[str, ...]) -> tuple[str, str, str]:
    """(introducción, cita «…», nota). La cita va en sub-superficie."""
    quote = ""
    idx = None
    for i, line in enumerate(lines):
        if line.strip().startswith("«"):
            quote, idx = line, i
            break
    if idx is None:
        return (" ".join(lines), "", "")
    return (" ".join(lines[:idx]).strip(), quote, " ".join(lines[idx + 1:]).strip())


def _scrub_widget(widget: QWidget) -> None:
    """Borra el texto de un widget y sus hijos ANTES de destruirlo, para no dejar
    contenido sensible retenido en objetos Qt.

    Sigue siendo UN solo mecanismo: `CuerpoDeTurno` redefine su `clear()` para
    vaciar además el documento con el que mide y el dato original, así que
    ningún sitio tiene que acordarse de purgar esas copias aparte."""
    for child in widget.findChildren(QLabel):
        child.clear()
        child.setProperty("fullTitle", None)
    for child in widget.findChildren(QTextEdit):
        child.clear()
    if isinstance(widget, (QLabel, QTextEdit)):
        widget.clear()
        widget.setProperty("fullTitle", None)


def _scrub_and_clear(layout) -> None:  # noqa: ANN001
    """Vaciado compartido con scrub previo: borra el contenido y DESLIGA del
    padre antes de destruir (un huérfano se seguiría pintando encima)."""
    limpiar(layout, _scrub_widget)


class ChatInput(QTextEdit):
    """Entrada persistente. Enter envía; Shift+Enter agrega línea. Nunca acepta
    texto enriquecido (sin HTML)."""

    submit = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("chatInput")
        self.setAcceptRichText(False)
        self.setFixedHeight(56)
        self.setTabChangesFocus(True)

    def keyPressEvent(self, event) -> None:  # noqa: ANN001
        key = event.key()
        is_return = key in (Qt.Key.Key_Return, Qt.Key.Key_Enter)
        shift = bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier)
        if is_return and not shift:
            event.accept()
            self.submit.emit()
            return
        super().keyPressEvent(event)


# Lo que la brasa vale en la cabecera, por estado de `EmberIndicator`. El
# límite se dice en el propio tooltip porque es real: «pensando» y «serena»
# comparten color y solo los separa el ritmo de la respiración, que «Reducir
# movimiento» apaga. En una captura estática son el mismo punto.
_BRASA_TEXTO = {
    "pensando": "pensando",
    "atencion": "algo espera tu respuesta",
    "sin_conexion": "proveedor no disponible",
    "pausada": "en pausa",
    "serena": "en reposo",
}
_BRASA_LIMITE = (
    "El punto no separa «pensando» de «en reposo» por el color: solo por el "
    "ritmo, y con «Reducir movimiento» tampoco."
)


class ConfirmationCard(QFrame):
    """Tarjeta que consume `ConfirmationView` (sin ref ni contenido en repr).
    Botones deshabilitados cuando `puede_confirmar=False`. Sí confirma; No
    dirige la intención estructurada de RECHAZO (jamás texto para el modelo)."""

    def __init__(self, view, parent: QWidget | None = None) -> None:  # noqa: ANN001
        super().__init__(parent)
        self.setObjectName("confirmCard")
        # El ancho lo fija el contenedor (responsive: min(640, viewport−32));
        # jamás `setFixedWidth(640)` incondicional. Así la cita recibe un ancho
        # definido y envuelve completa (sin height-for-width roto por el centro).
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(8)
        title = QLabel("CONFIRMACIÓN")
        title.setObjectName("cardTitle")
        layout.addWidget(title)
        layout.addSpacing(4)

        lead, quote, note = _split_confirm_lines(view.lineas)
        if lead:
            layout.addWidget(_plain(lead, "body"))
        if quote:
            layout.addWidget(sub_surface(quote))
        if note:
            layout.addWidget(_plain(note, "meta"))
        if view.reforzada:
            layout.addWidget(
                _plain("Es un dato sensible: confírmalo dos veces.", "meta")
            )
        if view.procesando:
            layout.addWidget(_plain("Procesando…", "meta"))

        layout.addSpacing(8)
        row = QHBoxLayout()
        row.setSpacing(8)
        self.si = QPushButton("Sí")
        self.si.setObjectName("primary")
        self.no = QPushButton("No")
        self.no.setObjectName("ghost")
        for button in (self.si, self.no):
            button.setEnabled(view.puede_confirmar)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setMinimumHeight(32)
            row.addWidget(button)
        self.si.setMinimumWidth(64)
        self.no.setMinimumWidth(64)
        row.addStretch(1)
        layout.addLayout(row)

    def apply_width(self, width: int) -> None:
        """Fija el ancho efectivo (responsive). Da a la cita un ancho definido
        para que envuelva completa y no se recorte.

        Y con el ancho, el alto que ese ancho exige. Un `QVBoxLayout` con
        etiquetas que envuelven no siempre propaga el alto-por-ancho hacia
        arriba: al estrechar la tarjeta, una línea que pasaba a dos se quedaba
        con el alto de una y se cortaba por abajo. Se vio al bajar la tarjeta
        de 476 a 430 px."""
        self.setFixedWidth(width)
        lay = self.layout()
        if lay is not None:
            alto = (lay.heightForWidth(width) if lay.hasHeightForWidth()
                    else lay.sizeHint().height())
            if alto > 0:
                self.setMinimumHeight(alto)


class ConversationView(QWidget):
    """Vista data-driven. Emite intenciones; nunca toca dominio."""

    send_requested = Signal(str)
    new_session_requested = Signal()
    delete_session_requested = Signal(str)
    attach_pdf_requested = Signal(str)
    remove_pdf_requested = Signal()
    study_requested = Signal()
    hands_requested = Signal()
    session_selected = Signal(str)
    confirm_requested = Signal()
    reject_requested = Signal()
    avatar_gesture_requested = Signal(object)  # enum, jamás texto del turno
    avatar_activity_requested = Signal(object)  # preparación, NO ánimo ni audio
    avatar_context_changed = Signal()  # v4 retira también actuación automática enviada
    companion_snapshot = Signal(object)  # mismo snapshot; nunca va al Player
    study_result = Signal(object)
    admitted_response = Signal(str)  # respuesta nueva admitida, nunca historial

    def set_companion_visible(self, visible: bool) -> None:
        self._companion_visible = visible
        from asuna.core.avatar import AvatarActivity
        if not visible:
            self.avatar_context_changed.emit()
        self.avatar_activity_requested.emit(
            AvatarActivity.PROCESSING if (self.isVisible() or visible) and self._avatar_preparing
            else AvatarActivity.IDLE)

    def present_avatar_gesture(self, gesture) -> None:
        if self.isVisible() or getattr(self, '_companion_visible', False):
            self.avatar_gesture_requested.emit(gesture)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._last_active: str | None = None
        self._sessions_open = False
        self._avatar_preparing = False  # estado cerrado, ningún contenido retenido
        self._pending_autoscroll = True
        self._follow_send_pending = False
        self._scroll_follow = True
        self._applying_scroll = False
        self._pending_old_value = 0
        self._confirm_card: QFrame | None = None
        # Filas del panel de sesiones VIVAS, indexadas por `session_id`
        # (identidad estable entre renders). Jamás guarda contenido: la fila
        # solo conoce el título seguro derivado del timestamp.
        self._filas: dict[str, QPushButton] = {}
        # Reconciliación del hilo. `_ultimo_snapshot` es la MISMA referencia
        # que ya posee el controlador (no una copia de los textos) y se olvida
        # obligatoriamente al cambiar de sesión, ocultar, purgar o cerrar.
        self._ultimo_snapshot: ConversationSnapshot | None = None
        self._modo_hilo: str | None = None
        self._turnos_vista: list = []          # referencias del controlador
        self._turnos_widgets: list[QWidget] = []
        self._banner: QWidget | None = None
        self._banner_texto: str | None = None
        self._thinking: QWidget | None = None
        self._confirmacion_vista = None        # última vista de confirmación
        # Métricas de la fuente del hilo para calcular el ancho NATURAL de las
        # burbujas del usuario sin recurrir al contenido en logs ni en repr. El
        # tamaño sale de `theme.HILO_PX`, el mismo que pinta el QSS: son la
        # misma decisión y no pueden separarse.
        chat_font = QFont("Segoe UI Variable")
        chat_font.setPixelSize(HILO_PX)
        self._chat_fm = QFontMetrics(chat_font)
        title_font = QFont("Segoe UI Variable")
        title_font.setPixelSize(13)
        self._title_fm = QFontMetrics(title_font)

        root = QHBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        self._study_desk = None
        self._study_open = False

        # ---- Panel de sesiones (persistente) ----
        self._panel = QFrame()
        self._panel.setObjectName("sessionsPanel")
        self._panel.setFixedWidth(280)
        panel_layout = QVBoxLayout(self._panel)
        panel_layout.setContentsMargins(14, 16, 14, 16)
        panel_layout.setSpacing(4)
        self._new_button = QPushButton("  Nueva conversación")
        self._new_button.setObjectName("sessionsNew")
        self._new_button.setIcon(make_icon("anadir", _NEW_ICON, 16))
        self._new_button.setIconSize(QSize(16, 16))
        self._new_button.setFixedHeight(36)
        self._new_button.setCursor(Qt.CursorShape.PointingHandCursor)
        panel_layout.addWidget(self._new_button)
        panel_layout.addSpacing(8)
        self._rows_host = QWidget()
        self._rows_layout = QVBoxLayout(self._rows_host)
        self._rows_layout.setContentsMargins(0, 0, 0, 0)
        self._rows_layout.setSpacing(4)
        panel_layout.addWidget(self._rows_host, 1)
        self._delete_button = QPushButton("Eliminar conversación…")
        self._delete_button.setObjectName("ghost")
        self._delete_button.setMinimumHeight(36)
        self._delete_button.setEnabled(False)
        self._delete_button.clicked.connect(self._ask_delete_session)
        panel_layout.addWidget(self._delete_button)
        root.addWidget(self._panel)

        # ---- Columna derecha ----
        right = QWidget()
        self._conversation_column = right
        right_outer = QVBoxLayout(right)
        right_outer.setContentsMargins(0, 0, 0, 0)
        right_outer.setSpacing(0)

        # ---- Cabecera de contexto (UI-2) ----
        # Presenta CUATRO hechos que ya existen, cada uno de su fuente:
        # el título de la superficie; la brasa, que `MainWindow.set_ember`
        # distribuye desde la disponibilidad real; el indicador de propuesta
        # pendiente, que sigue a `snapshot.confirmacion`; y el proveedor
        # configurado con su disponibilidad, el MISMO `ProviderChip` que el
        # riel, alimentado por la MISMA llamada `set_provider`.
        #
        # El conmutador «Sesiones» vive aquí en vez de en una fila propia: a
        # 900×600 dos barras apiladas se comían el hilo.
        #
        # La cabecera tiene DOS filas posibles. Normalmente usa una; cuando el
        # ancho que le queda no da para todo —abrir el panel de sesiones a
        # 900×600 se lo come casi un tercio—, el estado (propuesta pendiente y
        # proveedor) baja a la segunda en vez de recortar palabras. Las dos
        # filas son sublayouts del MISMO widget, así que mover un rótulo de una
        # a otra no lo reasigna de padre ni lo oculta.
        self._header = QFrame()
        self._header.setObjectName("conversationHeader")
        header_col = QVBoxLayout(self._header)
        header_col.setContentsMargins(24, 12, 24, 12)
        header_col.setSpacing(0)
        header_row = QHBoxLayout()
        header_row.setContentsMargins(0, 0, 0, 0)
        header_row.setSpacing(12)
        self._fila_navegacion = QHBoxLayout()
        self._fila_navegacion.setContentsMargins(0, 0, 0, 0)
        self._fila_navegacion.addStretch(1)
        header_col.addLayout(self._fila_navegacion)
        self._navegacion_arriba = False
        header_col.addLayout(header_row)
        self._fila_titulo = header_row
        self._fila_estado = QHBoxLayout()
        self._fila_estado.setContentsMargins(0, 0, 0, 0)
        self._fila_estado.setSpacing(header_row.spacing())   # el mismo, no otro
        self._fila_estado.addStretch(1)
        header_col.addLayout(self._fila_estado)
        self._cabecera_en_dos_filas = False
        self._reflow_en_curso = False

        self._toggle = QPushButton("Sesiones")
        self._toggle.setObjectName("sessionsToggle")
        self._toggle.setCheckable(True)
        self._toggle.setAccessibleName("Mostrar u ocultar sesiones")
        self._toggle.setToolTip("Abrir el historial de conversaciones")
        header_row.addWidget(self._toggle)
        self._options = QToolButton()
        self._options.setObjectName("conversationOptions")
        self._options.setText("···")
        self._options.setAccessibleName("Opciones de conversación y avatar")
        self._options.setToolTip("Avatar, compañía y preferencias")
        self._options.setMinimumSize(36, 36)
        self._options.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self._options_menu = QMenu(self._options)
        self._options_menu.setObjectName("conversationMenu")
        self._options.setMenu(self._options_menu)
        self._options.hide()  # activated when the window supplies real actions
        header_row.addWidget(self._options)

        self._ember = EmberIndicator(18)
        self._estado_brasa = "serena"
        # Qué es de verdad, comprobado en `ConversationBinder._ember_state`:
        # un RESUMEN técnico del turno, por prioridad —pensando, algo
        # esperando respuesta, proveedor no disponible, o en reposo—. No es
        # solo disponibilidad y no es un ánimo. UI-2 no cambia ese mapeo: lo
        # etiqueta con lo que hace.
        self._ember.setAccessibleName("Estado técnico de la conversación")
        header_row.addWidget(self._ember)
        self._titulo = QLabel("Conversación")
        self._titulo.setObjectName("surfaceTitle")
        self._titulo.setTextFormat(Qt.TextFormat.PlainText)
        header_row.addWidget(self._titulo)
        header_row.addStretch(1)

        # Informativo, sin acción: no abre nada ni confirma nada. Sin número:
        # la reserva de sesión admite UNA propuesta, pero contar en pantalla
        # exigiría demostrar el conteo y no aporta.
        self._pending = QLabel("Propuesta pendiente")
        self._pending.setObjectName("conversationPending")
        self._pending.setTextFormat(Qt.TextFormat.PlainText)
        self._pending.setAccessibleName("Propuesta pendiente")
        self._pending.setToolTip(
            "Hay una propuesta esperando tu respuesta. Nada se ha guardado "
            "todavía."
        )
        self._pending.setVisible(False)
        self._propuesta_visible = False
        header_row.addWidget(self._pending)

        self._chip = ProviderChip()
        header_row.addWidget(self._chip)
        self.set_ember_state(self._estado_brasa)
        # Ya están todas las piezas. El panel de sesiones se abre y se cierra
        # sin cambiar el tamaño de la VENTANA: la vista no recibe
        # `resizeEvent` y la cabecera sí. Ese es el aviso de recolocar.
        self._header.installEventFilter(self)
        right_outer.addWidget(self._header)

        # Hilo con QScrollArea real (sin scroll horizontal).
        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        scroll_body = QWidget()
        body_layout = QHBoxLayout(scroll_body)
        # El margen superior despega el primer turno del borde: pegado bajo el
        # botón «Sesiones» el hilo se leía cortado.
        body_layout.setContentsMargins(24, 20, 24, 12)
        self._body_layout = body_layout
        body_layout.addStretch(1)
        self._thread_col = QWidget()
        self._thread_col.setMaximumWidth(THREAD_MAX)
        self._thread_layout = QVBoxLayout(self._thread_col)
        self._thread_layout.setContentsMargins(0, 0, 0, 0)
        # El aire entre turnos lo fija `metricas.ritmo_hilo` por rango; aquí
        # solo se siembra el valor del arranque y `_apply_responsive` lo
        # mantiene al día.
        self._thread_layout.setSpacing(metricas.ritmo_hilo(self.width()))
        body_layout.addWidget(self._thread_col, 20)
        body_layout.addStretch(1)
        self._scroll.setWidget(scroll_body)
        # Último ancho de hilo ya aplicado; -1 fuerza el primer reparto.
        self._ancho_hilo = -1
        self._reflow_en_curso_hilo = False
        self._scroll.viewport().installEventFilter(self)
        self._thread_col.installEventFilter(self)
        right_outer.addWidget(self._scroll, 1)

        # Entrada persistente + acción «Enviar» accesible.
        input_wrap = QWidget()
        input_row = QHBoxLayout(input_wrap)
        input_row.setContentsMargins(24, 8, 24, 20)
        input_row.addStretch(1)
        input_col = QWidget()
        input_col.setObjectName("chatComposer")
        input_col.setMaximumWidth(THREAD_MAX)
        composer = QVBoxLayout(input_col)
        composer.setContentsMargins(12, 10, 12, 10)
        composer.setSpacing(6)
        self._composer = composer
        self._pdf_notice = QLabel()
        self._pdf_notice.setTextFormat(Qt.TextFormat.PlainText)
        self._pdf_notice.setWordWrap(True)
        self._pdf_notice.setObjectName("meta")
        self._pdf_notice.hide()
        composer.addWidget(self._pdf_notice)
        self._pdf_bar = QWidget()
        pdf_row = QHBoxLayout(self._pdf_bar)
        pdf_row.setContentsMargins(0, 0, 0, 0)
        pdf_row.setSpacing(8)
        self._pdf_attach = QPushButton("+ PDF")
        self._pdf_attach.setObjectName("plain")
        self._pdf_attach.setAccessibleName("Adjuntar o reemplazar PDF de esta conversación")
        self._pdf_attach.setToolTip("Lectura local · hasta 20 MB y 200 páginas · varias fuentes en una materia")
        self._pdf_attach.setMinimumHeight(32)
        self._pdf_attach.clicked.connect(self._choose_pdf)
        self._pdf_status = QLabel()
        self._pdf_status.setTextFormat(Qt.TextFormat.PlainText)
        self._pdf_status.setWordWrap(True)
        self._pdf_status.setMinimumWidth(0)
        self._pdf_status.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._pdf_remove = QPushButton("Quitar")
        self._pdf_remove.setObjectName("ghost")
        self._pdf_remove.setAccessibleName("Quitar PDF de esta conversación")
        self._pdf_remove.setToolTip("Retira el PDF del chat; conserva el archivo original y las respuestas anteriores")
        self._pdf_remove.setMinimumHeight(32)
        self._pdf_remove.clicked.connect(self.remove_pdf_requested.emit)
        self._pdf_open = QPushButton("Leer")
        self._pdf_open.setObjectName("ghost")
        self._pdf_open.setMinimumHeight(32)
        self._pdf_open.setAccessibleName("Leer páginas en la mesa de estudio")
        self._pdf_open.clicked.connect(self.study_requested.emit)
        self._pdf_open.hide()
        pdf_row.addWidget(self._pdf_status, 1)
        pdf_row.addWidget(self._pdf_open)
        pdf_row.addWidget(self._pdf_remove)
        composer.addWidget(self._pdf_bar)
        input_col_layout = QHBoxLayout()
        input_col_layout.setSpacing(10)
        composer.addLayout(input_col_layout)
        self._pdf_bar.hide()
        self._pdf_picker = None
        self._input = ChatInput()
        self._send_button = QPushButton("Enviar")
        self._send_button.setObjectName("primary")
        self._send_button.setFixedHeight(36)       # tamaño por código: no altera
        self._send_button.setMinimumWidth(76)       # el #primary del Gate
        self._send_button.setCursor(Qt.CursorShape.PointingHandCursor)
        input_col_layout.addWidget(self._input, 1)
        self._composer_tools_host = QWidget()
        composer_tools = QHBoxLayout(self._composer_tools_host)
        composer_tools.setContentsMargins(0, 0, 0, 0)
        composer_tools.addWidget(self._pdf_attach)
        composer_tools.addStretch(1)
        composer_tools.addWidget(self._send_button)
        composer.addWidget(self._composer_tools_host)
        input_row.addWidget(input_col, 20)
        input_row.addStretch(1)
        right_outer.addWidget(input_wrap)
        self._voice_layout = right_outer
        self._voice_bar = None

        root.addWidget(right, 1)

        # Timer hijo (se destruye con la vista: nunca dispara tras deleteLater).
        self._scroll_timer = QTimer(self)
        self._scroll_timer.setSingleShot(True)
        self._scroll_timer.setInterval(0)
        self._scroll_timer.timeout.connect(self._apply_scroll)
        self._scroll.verticalScrollBar().rangeChanged.connect(self._scroll_range_changed)
        self._scroll.verticalScrollBar().valueChanged.connect(self._scroll_value_changed)

        # Conexiones ÚNICAS de los widgets persistentes (sin duplicar en render).
        self._input.submit.connect(self._on_submit)
        self._send_button.clicked.connect(self._on_submit)
        self._new_button.clicked.connect(self.new_session_requested)
        self._toggle.clicked.connect(self._toggle_panel)

    # ------------------------------------------------------------------
    # Puerto de render
    # ------------------------------------------------------------------

    def set_ember_state(self, state: str) -> None:
        """La MISMA señal que reparte `MainWindow.set_ember`: el resumen
        técnico del turno que calcula `ConversationBinder._ember_state` —no
        solo disponibilidad, y no un ánimo: aquí no hay motor de presencia
        conectado—.

        El nombre accesible del punto es fijo, así que el estado se publica en
        la descripción y en el tooltip; si no, el valor no llegaba a nadie."""
        if state not in EmberIndicator.STATES:
            return
        self._estado_brasa = state
        self._ember.set_state(state)
        texto = _BRASA_TEXTO[state]
        self._ember.setAccessibleDescription(texto)
        self._ember.setToolTip(
            f"Estado técnico del turno: {texto}. No expresa un ánimo. "
            + _BRASA_LIMITE
        )

    def set_provider(self, proveedor: str, disponibilidad: str) -> None:
        """Proveedor CONFIGURADO y su disponibilidad, tal como los recibe el
        riel: mismo componente, mismas etiquetas, misma elisión y el mismo
        «—» cuando el estado es desconocido. No se codifica ningún nombre."""
        self._chip.set_state(proveedor, disponibilidad)
        # El texto cambia de ancho sin que nadie redimensione nada.
        self._reflow_cabecera()

    # ---- Cabecera: una fila o dos, según lo que de verdad quepa ----------

    @staticmethod
    def _ancho_pedido(w: QWidget) -> int:
        """Lo que el widget necesita para mostrarse entero, sin pasarse de su
        propio máximo. El chip de proveedor declara uno y nunca crecerá más:
        pedirle más sería reservar un sitio que no va a usar.

        Ojo con lo que eso NO significa. `ProviderChip` acorta su texto por
        número de caracteres y se topa por píxeles, y las dos reglas no se
        hablan: con un nombre largo su texto ya acortado puede seguir sin
        caber en su propio máximo. Eso es del chip —y del riel, que usa el
        mismo—, no de esta cabecera; aquí solo se respeta su tope."""
        return min(w.sizeHint().width(), w.maximumWidth())

    def _cabecera_cabe_en_una_fila(self) -> bool:
        """Se mide con lo que los propios widgets piden y con el ancho real de
        la cabecera. Sin umbrales de píxeles: la fuente, el idioma o un nombre
        de proveedor más largo cambian la cuenta, y la cuenta se rehace."""
        margenes = self._header.layout().contentsMargins()
        disponible = self._header.width() - margenes.left() - margenes.right()
        piezas = [w for w in (self._toggle, self._options, getattr(self, "_hands_entry", None), self._ember, self._titulo,
                              self._pending, self._chip)
                  if w is not None and w.isVisibleTo(self._header)]
        if not piezas:
            return True
        pedido = sum(self._ancho_pedido(w) for w in piezas)
        pedido += self._fila_titulo.spacing() * (len(piezas) - 1)
        return pedido <= disponible

    def _reflow_cabecera(self) -> None:
        """Baja el estado a una segunda fila cuando el título, la propuesta y
        el proveedor no caben juntos, y lo sube en cuanto vuelven a caber.

        La decisión se toma siempre sobre la misma cuenta —la de una sola
        fila— esté la cabecera como esté ahora, así que no oscila.

        Mover los rótulos y mostrarlos vuelve a disparar la geometría, así que
        esto se llama a sí mismo. Lo que arreglaba de verdad aquel defecto
        —cabecera en una fila con el aire de dos, y más alta de la cuenta— es
        escribir el aire al final SIEMPRE y desde el estado vigente, no desde
        la rama por la que se entró. El cerrojo es lo que impide que la
        recursión siga bajando; lo que quede sin resolver lo recoge el
        `resizeEvent` siguiente, que llega porque el alto cambió."""
        if self._header.width() <= 0 or self._reflow_en_curso:
            return              # aún sin layout, o ya estamos dentro
        self._reflow_en_curso = True
        try:
            margins = self._header.layout().contentsMargins()
            disponible = self._header.width() - margins.left() - margins.right()
            piezas = [w for w in (self._toggle, self._options, getattr(self, "_hands_entry", None), self._ember, self._titulo)
                      if w is not None and w.isVisibleTo(self._header)]
            pedido = sum(self._ancho_pedido(w) for w in piezas)
            pedido += self._fila_titulo.spacing() * max(0, len(piezas)-1)
            arriba = self._toggle.isVisibleTo(self._header) and pedido > disponible
            if arriba != self._navegacion_arriba:
                self._navegacion_arriba = arriba
                target = self._fila_navegacion if arriba else self._fila_titulo
                controls = [self._toggle, self._options]
                if hasattr(self, "_hands_entry"):
                    controls.append(self._hands_entry)
                for index, control in enumerate(controls):
                    self._fila_titulo.removeWidget(control)
                    self._fila_navegacion.removeWidget(control)
                    target.insertWidget(index, control)
            dos_filas = not self._cabecera_cabe_en_una_fila()
            if dos_filas != self._cabecera_en_dos_filas:
                self._cabecera_en_dos_filas = dos_filas
                origen = self._fila_titulo if dos_filas else self._fila_estado
                destino = self._fila_estado if dos_filas else self._fila_titulo
                for w in (self._pending, self._chip):
                    origen.removeWidget(w)
                    destino.addWidget(w)   # mismo padre: ni se reasigna ni se oculta
                # Defensivo y simétrico: mover entre sublayouts del mismo
                # padre no oculta nada —comprobado contando widgets vivos—,
                # pero si algún día lo hiciera, cada uno vuelve a su estado
                # verdadero: la propuesta al del modelo, el chip al suyo, que
                # es estar siempre.
                self._pending.setVisible(self._propuesta_visible)
                self._chip.setVisible(True)
            # Idempotente a propósito: el aire depende SOLO del estado actual,
            # nunca de la rama por la que se llegó. Y sale del ritmo que ya
            # declara `metricas`, no de un número nuevo.
            ventana = self.window()
            aire = metricas.espacio_columna(
                ventana.width() if ventana is not None else self.width())
            self._fila_navegacion.setContentsMargins(0, 0, 0, aire if arriba else 0)
            self._fila_estado.setContentsMargins(
                0, aire if self._cabecera_en_dos_filas else 0, 0, 0)
        finally:
            self._reflow_en_curso = False

    def eventFilter(self, objeto, evento) -> bool:  # noqa: ANN001
        if evento.type() == QEvent.Type.Resize:
            if objeto is self._header:
                self._reflow_cabecera()
            elif objeto in (self._scroll.viewport(), self._thread_col):
                # Abrir o cerrar el panel de sesiones no redimensiona la
                # ventana, así que la vista no se entera; el viewport del hilo
                # sí, y es el único que conoce el sitio verdadero. La columna
                # avisa aparte porque su ancho es el que manda para la
                # proporción de la burbuja y el de la tarjeta.
                self._reflow_hilo()
        return super().eventFilter(objeto, evento)

    def render(self, snapshot: ConversationSnapshot) -> None:
        self.companion_snapshot.emit(snapshot)
        from asuna.core.avatar import AvatarActivity
        self._avatar_preparing = snapshot.estado is ConversationState.SENDING
        if (snapshot.session_activa != self._last_active
                or (snapshot.estado not in {ConversationState.READY, ConversationState.PROVIDER_UNAVAILABLE}
                    and (self._ultimo_snapshot is None or snapshot.estado != self._ultimo_snapshot.estado))):
            self.avatar_context_changed.emit()
        self.avatar_activity_requested.emit(
            AvatarActivity.PROCESSING if (self.isVisible() or getattr(self, '_companion_visible', False)) and self._avatar_preparing
            else AvatarActivity.IDLE)
        # NO-OP ante un snapshot idéntico: sin cambios de modelo no se toca la
        # escena (el diagnóstico midió ~33 widgets creados y destruidos por
        # render aunque nada cambiara). La comparación es por VALOR sobre las
        # dataclasses congeladas del controlador.
        if self._ultimo_snapshot is not None and snapshot == self._ultimo_snapshot:
            return
        # CIERRE: purga inmediatamente el borrador aunque la sesión no cambie
        # (ningún contenido privado permanece en el input persistente).
        if snapshot.estado is ConversationState.CLOSED:
            self._input.clear()
            self._olvidar_snapshot()
        # Cambio de sesión: limpia el borrador de la sesión anterior. Un render
        # por evento (misma sesión) NO toca el borrador.
        elif (
            snapshot.session_activa != self._last_active
            and self._last_active is not None
        ):
            self._input.clear()
        # El indicador sigue a la propuesta REAL del snapshot: aparece con
        # ella y desaparece al confirmarla, rechazarla, cambiar de sesión o
        # fallar la operación, porque en todos esos casos el controlador
        # emite un snapshot sin `confirmacion`.
        self._propuesta_visible = snapshot.confirmacion is not None
        self._pending.setVisible(self._propuesta_visible)
        self._rebuild_sessions(snapshot)
        self._rebuild_thread(snapshot)
        if self._thinking is not None:
            label = self._thinking.findChild(QLabel, "thinking")
            if label is not None:
                label.setText(snapshot.actividad)
        self._update_input(snapshot)
        self._update_pdf(snapshot)
        self._apply_responsive()
        # Aparecer o desaparecer el indicador cambia lo que la cabecera pide.
        self._reflow_cabecera()
        self._ultimo_snapshot = snapshot   # referencia del controlador, sin copia

    def _update_pdf(self, snapshot: ConversationSnapshot) -> None:
        document = snapshot.document
        self._pdf_notice.setText(snapshot.document_notice or "")
        self._pdf_notice.setVisible(bool(snapshot.document_notice))
        self._pdf_bar.setVisible(document.name is not None or document.space_name is not None or snapshot.document_busy)
        self._pdf_attach.setVisible(document.available or document.name is not None)
        ready = snapshot.puede_enviar and snapshot.confirmacion is None and not snapshot.document_busy
        self._pdf_attach.setEnabled(ready and document.available)
        self._pdf_attach.setText("+ PDF")
        self._pdf_attach.setAccessibleName("Añadir PDF a la materia" if document.space_name is not None
                                          else "Cambiar PDF adjunto" if document.name else "Adjuntar PDF")
        self._pdf_remove.setVisible(document.name is not None and document.space_name is None)
        self._pdf_remove.setEnabled(ready)
        if snapshot.document_busy:
            label = "Procesando PDF…"
        elif document.space_name is not None:
            name = document.space_name if len(document.space_name) <= 26 else document.space_name[:23] + "…"
            label = f"{name} · {document.document_count} PDF"
        elif document.name:
            name = document.name if len(document.name) <= 22 else document.name[:19] + "…"
            label = f"{name}\n{document.pages} págs."
            if document.unreadable_pages:
                label += f" · {document.unreadable_pages} sin texto"
        else:
            label = "PDFs con texto"
        self._pdf_status.setText(label)
        self._pdf_status.setAccessibleName(label)
        self._pdf_status.setToolTip(document.space_name or document.name or "Documentos leídos localmente, con OCR si está preparado")
        if snapshot.estado is ConversationState.CLOSED and self._pdf_picker is not None:
            self._pdf_picker.reject()

    def _choose_pdf(self) -> None:
        snapshot = self._ultimo_snapshot
        if snapshot is None or not self._pdf_attach.isEnabled() or self._pdf_picker is not None:
            return
        session_id = snapshot.session_activa
        picker = QFileDialog(self, "Adjuntar PDF")
        from asuna.interfaces.desktop.theme import prepare_document_dialog
        prepare_document_dialog(picker)
        picker.setFileMode(QFileDialog.FileMode.ExistingFile)
        picker.setNameFilter("Documentos PDF (*.pdf)")
        picker.setWindowModality(Qt.WindowModality.WindowModal)
        self._pdf_picker = picker
        def selected(path):
            current = self._ultimo_snapshot
            if current is not None and current.session_activa == session_id and self._pdf_attach.isEnabled():
                self.attach_pdf_requested.emit(path)
        def finished(_):
            self._pdf_picker = None
            picker.setParent(None)
            picker.deleteLater()
        picker.fileSelected.connect(selected)
        picker.finished.connect(finished)
        picker.open()

    def _olvidar_snapshot(self) -> None:
        """Olvida el último snapshot aplicado (ocultamiento y cierre): la vista
        deja de retener referencias a los textos del controlador y el siguiente
        render se aplica siempre.

        NO toca el indicador de propuesta. Olvidar la referencia no vacía el
        hilo: la tarjeta de confirmación sigue montada. Apagar aquí el
        indicador dejaba la cabecera negando una propuesta que seguía en
        pantalla, porque al volver a Conversación nadie re-renderiza
        (`show_conversation_view` cambia la navegación y ya). El indicador lo
        fija `render` desde `snapshot.confirmacion`, y en el cierre esa misma
        llamada lo apaga acto seguido."""
        self._ultimo_snapshot = None

    def hideEvent(self, event) -> None:  # noqa: ANN001
        if not getattr(self, '_companion_visible', False):
            self.avatar_context_changed.emit()
        self._olvidar_snapshot()
        super().hideEvent(event)

    def showEvent(self, event) -> None:  # noqa: ANN001
        from asuna.core.avatar import AvatarActivity
        super().showEvent(event)
        self.avatar_activity_requested.emit(
            AvatarActivity.PROCESSING if self._avatar_preparing else AvatarActivity.IDLE)

    def clear_input(self) -> None:
        self._input.clear()

    def install_options(self, actions) -> None:
        self._options_menu.clear()
        self._options_menu.addActions(actions)
        self._options.setVisible(bool(actions))
        self._reflow_cabecera()

    def install_hands_entry(self) -> None:
        """Entrada propia, también visible cuando la barra de voz sustituye al compositor."""
        if hasattr(self, "_hands_entry"):
            return
        self._hands_entry = QPushButton("Manos")
        self._hands_entry.setObjectName("ghost")
        self._hands_entry.setAccessibleName("Abrir Manos: nueva tarea y actividad")
        self._hands_entry.setToolTip("Preparar tareas y revisar lo que Shoko hizo en tu PC · Ctrl+Shift+H")
        self._hands_entry.setMinimumHeight(32)
        self._hands_entry.clicked.connect(self.hands_requested.emit)
        target = self._fila_navegacion if self._navegacion_arriba else self._fila_titulo
        target.insertWidget(2, self._hands_entry)
        self._reflow_cabecera()

    def install_observation_bar(self, bar: QWidget) -> None:
        self._header.layout().addWidget(bar)

    def prepare_hands_draft(self, text: str) -> bool:
        """No reemplaza un borrador ajeno ni envía la petición automáticamente."""
        current = self._input.toPlainText().strip()
        if current and current != text.strip():
            return False
        self._input.setPlainText(text)
        self._input.setFocus()
        return True

    def install_study_desk(self, desk) -> None:
        if self._study_desk is not None:
            raise RuntimeError("La mesa de estudio ya está conectada")
        self._study_desk = desk
        self.layout().insertWidget(1, desk, 1)
        desk.hide()
        desk.close_requested.connect(lambda: self.set_study_open(False))
        self._pdf_open.show()

    def set_study_open(self, visible: bool) -> None:
        if self._study_desk is None:
            return
        self._study_open = bool(visible)
        if visible:
            self._sessions_open = False
        self._apply_responsive()

    def show_study_response(self) -> None:
        # Keep source and chat beside each other where both remain readable.
        if self.width() < 900:
            self.set_study_open(False)

    def _apply_study_layout(self):
        if self._study_desk is None:
            return
        side_by_side = self.width() >= 900
        if self._study_open and side_by_side:
            self._study_desk.setFixedWidth(min(560, self.width() // 2))
        else:
            self._study_desk.setMinimumWidth(320)
            self._study_desk.setMaximumWidth(16777215)
        self._conversation_column.setVisible(not self._study_open or side_by_side)
        self._study_desk.setVisible(self._study_open)

    def install_suggestion_card(self, card: QWidget) -> None:
        self._voice_layout.insertWidget(2, card)

    def install_voice_bar(self, bar: QWidget) -> None:
        if self._voice_bar is not None:
            raise RuntimeError("La voz ya está conectada")
        self._voice_bar = bar
        bar.attach_composer(self._pdf_attach, self._send_button)
        self._composer_tools_host.hide()
        self._composer.addWidget(bar)

    def draft_revision(self) -> int:
        return self._input.document().revision()

    def present_admitted_response(self, text: str) -> None:
        self.admitted_response.emit(text)

    def open_speech_turn(self):
        voice = getattr(self, "_voice_output", None)
        return voice.begin_turn() if voice is not None else None

    def input_text(self) -> str:
        return self._input.toPlainText()

    def set_draft(self, text: str) -> None:
        self._input.setPlainText(text)

    # ------------------------------------------------------------------
    # Reconstrucción de superficies
    # ------------------------------------------------------------------

    def _rebuild_sessions(self, snapshot: ConversationSnapshot) -> None:
        """Reconciliación KEYED por `session_id`: una instancia de fila por
        sesión mientras siga presente.

        Antes se destruía y recreaba el panel entero en cada render: con 96
        sesiones, un simple cambio de «pensando» reconstruía 97 filas y 194
        etiquetas (291 widgets) que no habían cambiado. Ahora solo entran las
        altas, salen las bajas y las supervivientes se actualizan EN SITIO;
        un reordenamiento mueve las MISMAS instancias."""
        self._new_button.setEnabled(not snapshot.creando and not snapshot.eliminando)
        self._delete_button.setEnabled(snapshot.puede_enviar and not snapshot.eliminando
                                       and snapshot.confirmacion is None
                                       and snapshot.session_activa is not None)
        self._delete_button.setToolTip("Primero resuelve cualquier propuesta pendiente.")
        vistas = {s.session_id: s for s in snapshot.sesiones}

        # --- Bajas: scrub sincrónico y destrucción (privacidad primero). ---
        for sid in [k for k in self._filas if k not in vistas]:
            fila = self._filas.pop(sid)
            self._rows_layout.removeWidget(fila)
            _scrub_widget(fila)
            fila.setParent(None)
            fila.deleteLater()

        # --- Altas y actualización EN SITIO de las supervivientes. ---
        ancho = self._session_title_width()
        for s in snapshot.sesiones:
            fila = self._filas.get(s.session_id)
            if fila is None:
                fila = self._session_row(s)          # conecta EXACTAMENTE una vez
                self._filas[s.session_id] = fila
            else:
                self._actualizar_fila(fila, s, ancho)

        # --- Orden: mueve las MISMAS instancias, sin destruir ninguna. ---
        actual = [
            self._rows_layout.itemAt(i).widget()
            for i in range(self._rows_layout.count())
            if self._rows_layout.itemAt(i).widget() is not None
        ]
        deseado = [self._filas[s.session_id] for s in snapshot.sesiones]
        if actual != deseado:
            while self._rows_layout.count():
                self._rows_layout.takeAt(0)          # sin destruir: solo desliga
            for fila in deseado:
                self._rows_layout.addWidget(fila)
            self._rows_layout.addStretch(1)

    def _actualizar_fila(self, fila, s, ancho: int) -> None:  # noqa: ANN001
        """Actualiza una fila EXISTENTE. Solo escribe lo que cambió y hace
        repolish únicamente si el estado activo cambió."""
        titulo = fila.findChild(QLabel, "sessionTitle")
        if titulo is not None:
            if titulo.property("fullTitle") != s.titulo:
                titulo.setProperty("fullTitle", s.titulo)
            elidido = self._title_fm.elidedText(
                s.titulo, Qt.TextElideMode.ElideRight, ancho
            )
            if titulo.text() != elidido:
                titulo.setText(elidido)
        meta = fila.findChild(QLabel, "sessionMeta")
        if meta is not None:
            texto = f"{s.turnos} turnos"
            if meta.text() != texto:
                meta.setText(texto)
        activo = "true" if s.activa else None
        if fila.property("active") != activo:
            fila.setProperty("active", activo)
            estilo = fila.style()
            estilo.unpolish(fila)
            estilo.polish(fila)

    def _session_title_width(self) -> int:
        window = self.window()
        w = window.width() if window is not None else self.width()
        panel = 280 if w >= 1280 else 216
        return max(120, panel - 56)  # menos márgenes del panel/fila

    def _reelide_session_titles(self) -> None:
        """Re-aplica la elisión de los títulos de sesión al ancho ACTUAL del
        panel. Al estrechar la ventana el título no queda recortado; al ampliarla
        recupera la versión adecuada. Siempre una línea, sin tooltip ni
        exposición de contenido (el título es el timestamp seguro conservado en
        la propiedad `fullTitle`)."""
        width = self._session_title_width()
        try:
            titles = [
                lbl for lbl in self._rows_host.findChildren(QLabel)
                if lbl.objectName() == "sessionTitle"
            ]
            for lbl in titles:
                full = lbl.property("fullTitle")
                if isinstance(full, str):
                    lbl.setText(self._title_fm.elidedText(
                        full, Qt.TextElideMode.ElideRight, width
                    ))
        except RuntimeError:
            return  # alguna fila se destruyó durante el reflujo

    def _session_row(self, s) -> QPushButton:  # noqa: ANN001
        button = QPushButton()
        button.setObjectName("sessionRow")
        if s.activa:
            button.setProperty("active", "true")
        layout = QVBoxLayout(button)
        layout.setContentsMargins(12, 8, 12, 8)
        layout.setSpacing(2)
        title = QLabel()
        title.setObjectName("sessionTitle")
        title.setTextFormat(Qt.TextFormat.PlainText)
        # Conserva el título original SEGURO (el timestamp del `SessionItemView`,
        # nunca contenido conversacional) para poder re-elidirlo al cambiar el
        # ancho del panel. Propiedad dinámica: no se expone en repr ni en logs.
        title.setProperty("fullTitle", s.titulo)
        # Título en UNA línea con elisión real al ancho actual.
        title.setText(self._title_fm.elidedText(
            s.titulo, Qt.TextElideMode.ElideRight, self._session_title_width()
        ))
        layout.addWidget(title)
        meta = QLabel(f"{s.turnos} turnos")
        meta.setObjectName("sessionMeta")
        layout.addWidget(meta)
        button.setMinimumHeight(56)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        sid = s.session_id
        button.clicked.connect(lambda: self.session_selected.emit(sid))
        return button

    def _rebuild_thread(self, snapshot: ConversationSnapshot) -> None:
        bar = self._scroll.verticalScrollBar()
        at_bottom = bar.value() >= bar.maximum() - _AUTOSCROLL_MARGIN
        session_changed = snapshot.session_activa != self._last_active
        self._pending_old_value = bar.value()

        offline = snapshot.disponibilidad in ("sin_conexion", "no_disponible")
        has_content = bool(snapshot.turnos) or snapshot.confirmacion is not None
        offline_msg = (
            _OFFLINE_BANNER if snapshot.disponibilidad == "sin_conexion"
            else _UNAVAILABLE_BANNER
        )

        if (
            not has_content
            and not snapshot.pensando
            and not snapshot.aviso
            and not offline
        ):
            modo = "vacio"
        elif offline and not has_content and not snapshot.pensando:
            modo = "offline_vacio"
        else:
            modo = "contenido"

        # Un cambio de MODO o de sesión rehace la escena desde cero (transición
        # infrecuente); dentro de «contenido» todo es incremental.
        if modo != self._modo_hilo or session_changed:
            self._reconstruir_hilo(modo, snapshot, offline_msg)
        else:
            self._reconciliar_hilo(snapshot, offline_msg)

        self._last_active = snapshot.session_activa
        self._pending_autoscroll = self._follow_send_pending or should_autoscroll(
            at_bottom or self._scroll_follow, session_changed,
        )
        self._scroll_timer.start()  # ajusta el scroll tras recomputar el layout

    # ---- Reconciliación del hilo -------------------------------------

    def _destruir(self, widget) -> None:  # noqa: ANN001
        """Retira del layout, purga el contenido y programa la destrucción."""
        if widget is None:
            return
        self._thread_layout.removeWidget(widget)
        _scrub_widget(widget)
        widget.setParent(None)
        widget.deleteLater()

    def _reconstruir_hilo(self, modo, snapshot, offline_msg) -> None:  # noqa: ANN001
        """Escena desde cero: solo al cambiar de MODO (vacío/offline/contenido)
        o de sesión. Deja los punteros de slot coherentes."""
        _scrub_and_clear(self._thread_layout)
        self._confirm_card = None
        self._confirmacion_vista = snapshot.confirmacion
        self._banner = None
        self._banner_texto = None
        self._thinking = None
        self._turnos_vista = []
        self._turnos_widgets = []
        self._modo_hilo = modo
        center = Qt.AlignmentFlag.AlignHCenter

        if modo == "vacio":
            # Estado vacío: centro óptico (~38%), bloque de presencia de 360.
            self._thread_layout.addStretch(2)
            self._thread_layout.addWidget(_presence(), 0, center)
            self._thread_layout.addStretch(3)
            return
        if modo == "offline_vacio":
            # Offline sin contenido: banner ARRIBA + presencia hueca centrada.
            self._banner = make_banner(offline_msg)
            self._banner_texto = offline_msg
            self._thread_layout.addWidget(self._banner)
            self._thread_layout.addStretch(1)
            self._thread_layout.addWidget(_offline_presence(), 0, center)
            self._thread_layout.addStretch(1)
            return
        # Contenido: se APILA DESDE ABAJO; el último elemento queda cerca del
        # compositor cuando no llena el viewport, y cuando lo supera el stretch
        # se colapsa y hay scroll.
        texto_banner = snapshot.aviso or (
            offline_msg
            if snapshot.disponibilidad in ("sin_conexion", "no_disponible")
            else None
        )
        if texto_banner:
            self._banner = make_banner(texto_banner)
            self._banner_texto = texto_banner
            self._thread_layout.addWidget(self._banner)
        self._thread_layout.addStretch(1)  # ancla inferior (no combina vacíos)
        for turn in snapshot.turnos:
            widget = self._turn_widget(turn)
            self._turnos_widgets.append(widget)
            self._thread_layout.addWidget(widget)
        self._turnos_vista = list(snapshot.turnos)
        if snapshot.confirmacion is not None:
            self._montar_confirmacion(snapshot.confirmacion)
        if snapshot.pensando:
            self._thinking = _thinking()
            self._thread_layout.addWidget(self._thinking)

    def _montar_confirmacion(self, confirmacion) -> None:  # noqa: ANN001
        """Crea la tarjeta y conecta sus botones EXACTAMENTE una vez."""
        card = ConfirmationCard(confirmacion)
        card.apply_width(self._confirm_width())
        card.si.clicked.connect(lambda: self.confirm_requested.emit())
        card.no.clicked.connect(lambda: self.reject_requested.emit())
        self._confirm_card = card
        indice = self._indice_base() + len(self._turnos_widgets)
        self._thread_layout.insertWidget(
            indice, card, 0, Qt.AlignmentFlag.AlignHCenter
        )

    def _indice_base(self) -> int:
        """Índice del primer turno: tras el banner (si existe) y el stretch."""
        return (1 if self._banner is not None else 0) + 1

    @staticmethod
    def _mismo_turno(a, b) -> bool:  # noqa: ANN001
        """Mismo turno salvo por `guardado` (optimista → persistido)."""
        return a.rol == b.rol and a.texto == b.texto

    def _reconciliar_hilo(self, snapshot, offline_msg) -> None:  # noqa: ANN001
        """Actualiza SOLO lo que cambió dentro del modo «contenido»: banner,
        turnos (ventana deslizante), confirmación y «pensando» son slots
        independientes."""
        # --- Banner (aviso / offline): puntual. ---
        texto_banner = snapshot.aviso or (
            offline_msg
            if snapshot.disponibilidad in ("sin_conexion", "no_disponible")
            else None
        )
        if texto_banner != self._banner_texto:
            self._destruir(self._banner)
            self._banner = None
            self._banner_texto = texto_banner
            if texto_banner:
                self._banner = make_banner(texto_banner)
                self._thread_layout.insertWidget(0, self._banner)

        # --- Turnos: alineación por ventana deslizante. ---
        nuevos = list(snapshot.turnos)
        viejos = self._turnos_vista
        salen = 0
        for k in range(len(viejos) + 1):
            cola = viejos[k:]
            if len(cola) <= len(nuevos) and all(
                self._mismo_turno(a, b) for a, b in zip(cola, nuevos)
            ):
                salen = k
                break
        else:
            salen = len(viejos)
        for widget in self._turnos_widgets[:salen]:
            self._destruir(widget)
        self._turnos_widgets = self._turnos_widgets[salen:]
        conservados = viejos[salen:]
        # Turno conservado que pasó de optimista a persistido: se rehace SOLO
        # ese widget, en su misma posición.
        for i, (antes, ahora) in enumerate(zip(conservados, nuevos)):
            if antes.guardado != ahora.guardado:
                indice = self._indice_base() + i
                self._destruir(self._turnos_widgets[i])
                widget = self._turn_widget(ahora)
                self._turnos_widgets[i] = widget
                self._thread_layout.insertWidget(indice, widget)
        # Altas al final del hilo.
        for turn in nuevos[len(conservados):]:
            widget = self._turn_widget(turn)
            indice = self._indice_base() + len(self._turnos_widgets)
            self._turnos_widgets.append(widget)
            self._thread_layout.insertWidget(indice, widget)
        self._turnos_vista = nuevos

        # --- Confirmación: puntual, sin tocar el historial. ---
        quiere = snapshot.confirmacion
        if quiere is None:
            if self._confirm_card is not None:
                self._destruir(self._confirm_card)
                self._confirm_card = None
        elif self._confirm_card is None:
            self._montar_confirmacion(quiere)
        elif self._confirmacion_vista != quiere:
            self._destruir(self._confirm_card)
            self._confirm_card = None
            self._montar_confirmacion(quiere)
        self._confirmacion_vista = quiere

        # --- «Pensando»: puntual, sin tocar turnos ni sesiones. ---
        if snapshot.pensando and self._thinking is None:
            self._thinking = _thinking()
            self._thread_layout.addWidget(self._thinking)
        elif not snapshot.pensando and self._thinking is not None:
            self._destruir(self._thinking)
            self._thinking = None

    def _apply_scroll(self) -> None:
        try:
            self._applying_scroll = True
            bar = self._scroll.verticalScrollBar()
            if self._pending_autoscroll:
                bar.setValue(bar.maximum())
            else:
                bar.setValue(min(self._pending_old_value, bar.maximum()))
            self._follow_send_pending = False
        except RuntimeError:
            return  # la vista se destruyó antes de aplicar el scroll
        finally:
            self._applying_scroll = False

    def _scroll_range_changed(self, _minimum: int, _maximum: int) -> None:
        # QTextDocument y el layout pueden publicar el alto después del render.
        # Seguir por cambios reales del rango, no por sleeps ni N pasadas ciegas.
        if self._scroll_follow:
            self._pending_autoscroll = True
            self._scroll_timer.start()

    def _scroll_value_changed(self, value: int) -> None:
        if not self._applying_scroll:
            bar = self._scroll.verticalScrollBar()
            self._scroll_follow = value >= bar.maximum() - _AUTOSCROLL_MARGIN
            if not self._scroll_follow:
                self._follow_send_pending = False
                self._pending_autoscroll = False
                self._pending_old_value = value

    # ---- Anchos responsive (recalculados en cada render / resize) ----

    def _thread_column_width(self) -> int:
        """Ancho útil de la columna del hilo, MEDIDO sobre el sitio que de
        verdad hay, acotado a THREAD_MAX.

        Antes se reconstruía con aritmética a partir del ancho de ventana, y
        esa cuenta daba el panel de sesiones por ausente por debajo de
        `SESSIONS_HIDE_BELOW`. Con el panel abierto a mano a 900×600 sobraban
        280 px en la cuenta: la tarjeta de confirmación se quedaba en 640
        cuando solo había 532 de sitio, y la burbuja del usuario se salía igual.
        Se mide sobre el `QScrollArea` RESERVANDO siempre el ancho de la barra
        de desplazamiento, aunque ahora mismo no esté. Preguntarle al viewport
        sería más directo pero se muerde la cola: estrechar la tarjeta cambia
        el alto, el alto hace aparecer la barra, la barra quita ocho píxeles al
        viewport y hay que rehacer la cuenta. Reservándolos siempre, el número
        sale a la primera y nunca se pasa; a cambio, cuando no hay barra
        quedan esos ocho píxeles sin usar, repartidos por los muelles."""
        barra = self._scroll.verticalScrollBar().sizeHint().width()
        util = self._scroll.width() - 2 * self._scroll.frameWidth() - barra
        if util > 0:
            margenes = self._body_layout.contentsMargins()
            area = util - margenes.left() - margenes.right()
        else:
            # Todavía sin geometría (se pide un ancho antes del primer
            # reparto). Se estima con la ventana, como se hacía siempre; en
            # cuanto haya viewport, el `resizeEvent` lo corrige.
            window = self.window()
            w = window.width() if window is not None else self.width()
            panel = 0 if w < SESSIONS_HIDE_BELOW else (280 if w >= 1280 else 216)
            area = w - metricas.ancho_riel(w) - panel - 48
        return max(200, min(THREAD_MAX, area))

    def _ancho_columna(self) -> int:
        """La columna de lectura: no es todo el hueco disponible, sino la parte
        que la composición le da —vive entre dos muelles— acotada al máximo de
        lectura. El 82 % de la dirección A es sobre ESTO; medido sobre el hueco
        entero, la burbuja salía al 90 % en los rangos estrechos.

        Es una cuenta y no una medida a propósito. Medir `_thread_col.width()`
        sería más directo, pero ese ancho depende de lo que midan sus hijos, y
        sus hijos se dimensionan a partir de esta función: la cuenta se mordía
        la cola y tardaba tres vueltas de layout en asentarse. Los factores
        salen del propio layout, así que si algún día cambian, esto los sigue.
        """
        disponible = self._thread_column_width()
        lay = self._body_layout
        total = sum(lay.stretch(i) for i in range(lay.count()))
        propio = lay.stretch(lay.indexOf(self._thread_col))
        if total <= 0 or propio <= 0:
            return max(200, min(THREAD_MAX, disponible))
        return max(200, min(THREAD_MAX, disponible * propio // total))

    def _bubble_text_cap(self) -> int:
        """Ancho MÁXIMO del texto de una burbuja del usuario: min(592, 82% de la
        columna) menos el relleno. El 82 % es el de la dirección A: la voz de
        el usuario ocupa casi toda la columna, pero nunca del todo, para que se lea de
        un vistazo de quién es cada turno."""
        col = self._ancho_columna()
        return max(120, min(_BUBBLE_MAX, int(_BUBBLE_RATIO * col)) - 2 * _BUBBLE_PAD)

    def _natural_text_width(self, text: str) -> int:
        """Ancho natural del texto (línea más ancha respetando los saltos
        explícitos), acotado al tope de la burbuja. Nunca usa el contenido en
        logs ni en nombres de objeto."""
        cap = self._bubble_text_cap()
        widest = 0
        for line in text.split("\n"):
            widest = max(widest, self._chat_fm.horizontalAdvance(line))
        return max(1, min(widest + 3, cap))

    def _confirm_width(self) -> int:
        return min(_CONFIRM_MAX, self._ancho_columna() - 32)

    def _reflow_confirm(self) -> None:
        card = self._confirm_card
        if card is None:
            return
        try:
            card.apply_width(self._confirm_width())
        except RuntimeError:
            self._confirm_card = None  # la tarjeta ya se destruyó

    def _reflow_hilo(self) -> None:
        """Reajusta lo que ya está montado al ancho que hay ahora: la tarjeta
        y las burbujas del usuario, que son las dos cosas del hilo con ancho fijo.

        No reconstruye nada —el render sigue siendo incremental—: solo cambia
        el ancho de los widgets vivos, y solo cuando el ancho cambió de
        verdad, así que arrastrar el borde de la ventana no dispara trabajo
        por cada píxel.

        Converge AQUÍ, en una sola pasada, en vez de dejar que el layout lo
        haga en siete: estrechar la tarjeta puede hacer aparecer la barra de
        desplazamiento, que quita ocho píxeles al viewport y obliga a repetir
        la cuenta. Dejándolo a los eventos, cualquiera que mire antes de que
        acabe —una prueba, el generador de capturas— ve un estado a medias."""
        if self._reflow_en_curso_hilo:
            return
        self._reflow_en_curso_hilo = True
        try:
            for _ in range(4):
                if not self._aplicar_ancho_del_hilo():
                    break
                cuerpo_scroll = self._scroll.widget()
                if cuerpo_scroll is not None and cuerpo_scroll.layout() is not None:
                    cuerpo_scroll.layout().activate()
        finally:
            self._reflow_en_curso_hilo = False

    def _aplicar_ancho_del_hilo(self) -> bool:
        """Una vuelta: acota la columna y reajusta lo que depende de ella.
        Devuelve si algo cambió, para saber si hace falta otra."""
        # Lo primero, la restricción de TODA la columna: por ancha que sea la
        # pieza más ancha, la columna no puede pasar del sitio que hay. Sin
        # esto, un texto sin espacios imponía su mínimo y empujaba el hilo
        # entero fuera del viewport, con tarjeta y burbuja bien dimensionadas.
        disponible = self._thread_column_width()
        tope = min(THREAD_MAX, disponible)
        if self._thread_col.maximumWidth() != tope:
            self._thread_col.setMaximumWidth(tope)
        ancho = self._ancho_columna()
        if ancho == self._ancho_hilo:
            return False
        self._ancho_hilo = ancho
        self._reflow_confirm()
        for holder in self._turnos_widgets:
            try:
                burbuja = holder.findChild(QFrame, "userTurn")
            except RuntimeError:
                continue           # el turno ya se destruyó
            if burbuja is None:
                continue           # turno de Shoko: se estira solo
            cuerpo = burbuja.findChild(CuerpoDeTurno)
            if cuerpo is not None:
                # Lo que ocupa es lo que se PINTA, no el dato: un `\r` que Qt
                # convirtió en salto de párrafo no mide lo mismo suelto.
                cuerpo.setFixedWidth(
                    self._natural_text_width(cuerpo.representacion_pintada()))
        return True

    def _turn_widget(self, turn) -> QWidget:  # noqa: ANN001
        holder = QWidget()
        row = QHBoxLayout(holder)
        row.setContentsMargins(0, 0, 0, 0)
        if turn.rol == "user":
            row.addStretch(1)
            bubble = QFrame()
            bubble.setObjectName("userTurn")
            inner = QVBoxLayout(bubble)
            inner.setContentsMargins(_BUBBLE_PAD, _BUBBLE_PAD_V,
                                     _BUBBLE_PAD, _BUBBLE_PAD_V)
            inner.setSpacing(4)
            body = CuerpoDeTurno(turn.texto)
            # Ancho natural real (métricas de fuente): frases breves en una línea;
            # el texto largo envuelve solo al alcanzar el tope. Se mide sobre lo
            # que se PINTA, que es lo que ocupa sitio.
            body.setFixedWidth(
                self._natural_text_width(body.representacion_pintada()))
            inner.addWidget(body)
            if not turn.guardado:
                inner.addWidget(_unsaved_note())
            row.addWidget(bubble)
        else:
            bubble = QFrame()
            bubble.setObjectName("asunaThread")
            inner = QVBoxLayout(bubble)
            # Sangría de la hebra y casi nada de aire propio: el que separa un
            # turno del siguiente es el ritmo del hilo, no el relleno de cada
            # uno.
            inner.setContentsMargins(_HEBRA_SANGRIA, 2, 0, 2)
            inner.setSpacing(4)
            nombre = _plain(NOMBRE_PERSONAJE, "cardTitle")
            inner.addWidget(nombre)
            body_text, sources = split_sources(turn.texto)
            inner.addWidget(CuerpoDeTurno(body_text, formato=True))
            if sources:
                inner.addWidget(_plain("Fuentes consultadas", "cardTitle"))
                for title, url in sources:
                    inner.addWidget(WebSourceLabel(title, url))
            if not turn.guardado:
                inner.addWidget(_unsaved_note())
            row.addWidget(bubble, 1)
        return holder

    def _update_input(self, snapshot: ConversationSnapshot) -> None:
        was_enabled = self._input.isEnabled()
        self._input.setEnabled(snapshot.puede_enviar)
        self._send_button.setEnabled(snapshot.puede_enviar)
        self._input.setPlaceholderText(self._placeholder(snapshot))
        # Al volver a estar disponible, restaura el foco razonablemente.
        if snapshot.puede_enviar and not was_enabled:
            self._input.setFocus()

    def _ask_delete_session(self) -> None:
        snapshot = self._ultimo_snapshot
        if not self._delete_button.isEnabled() or snapshot is None:
            return
        sid = snapshot.session_activa
        if sid is None:
            return
        dialog = QMessageBox(self)
        dialog.setWindowTitle("Eliminar conversación")
        dialog.setTextFormat(Qt.TextFormat.PlainText)
        dialog.setText("¿Eliminar el historial y el resumen de esta conversación?")
        dialog.setInformativeText("No se puede deshacer desde Shoko. Tus recuerdos del Cuaderno y recordatorios no se borran.")
        dialog.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        dialog.button(QMessageBox.StandardButton.Yes).setText("Eliminar")
        dialog.button(QMessageBox.StandardButton.No).setText("Conservar")
        dialog.setDefaultButton(QMessageBox.StandardButton.No)
        if dialog.exec() == QMessageBox.StandardButton.Yes:
            self.delete_session_requested.emit(sid)

    def flush_scroll(self) -> None:
        """Aplica de inmediato el autoscroll pendiente (para el pipeline de
        capturas, sin bucle de eventos que dispare el timer)."""
        self._apply_scroll()

    def follow_latest_on_send(self) -> None:
        """Solo el binder, tras un envío ACEPTADO, solicita seguir el turno.

        El latch conserva esa intención si la respuesta y otro render llegan
        antes del timer de layout. Una vez abajo vuelve la regla de lectura:
        si el usuario sube manualmente mientras espera, la respuesta no lo arrastra.
        Sin animación que compita con el scroll ni excepción a movimiento reducido.
        """
        self._follow_send_pending = True
        self._scroll_follow = True
        self._pending_autoscroll = True
        self._scroll_timer.start()

    @staticmethod
    def _placeholder(snapshot: ConversationSnapshot) -> str:
        if snapshot.pensando:
            return ""  # el indicador «Pensando…» del hilo es la única señal
        if snapshot.confirmacion is not None:
            # Invita a los botones o a un ajuste; JAMÁS a mandar «sí/no» al modelo.
            return "Responde con los botones, o escribe un ajuste…"
        if snapshot.disponibilidad in ("sin_conexion", "no_disponible"):
            return "Sigo aquí; puedes intentarlo de nuevo."
        return f"Escribe a {NOMBRE_PERSONAJE}…"

    # ------------------------------------------------------------------
    # Intenciones y adaptación
    # ------------------------------------------------------------------

    def _on_submit(self) -> None:
        text = self._input.toPlainText()
        if not text.strip():
            return  # texto vacío: no emite
        self.send_requested.emit(text)

    def _toggle_panel(self) -> None:
        self._study_open = False
        self._sessions_open = not self._sessions_open
        self._apply_responsive()

    def resizeEvent(self, event) -> None:  # noqa: ANN001
        self._apply_responsive()
        self._reflow_hilo()     # el hilo se reajusta al sitio que quede
        super().resizeEvent(event)

    def _apply_responsive(self) -> None:
        window = self.window()
        width = window.width() if window is not None else self.width()
        self._toggle.setVisible(True)
        self._toggle.setChecked(self._sessions_open)
        self._apply_study_layout()
        self._panel.setVisible(self._sessions_open)
        self._panel.setFixedWidth(216 if self.width() < 1000 else 280)
        # El ritmo del hilo es el del rango vigente: cambia con la ventana y se
        # aplica sobre los turnos que ya están montados, sin reconstruir uno.
        # Solo si cambió: `setSpacing` invalida el layout aunque le des el
        # mismo número, y esto corre en cada render.
        ritmo = metricas.ritmo_hilo(width)
        if ritmo != self._thread_layout.spacing():
            self._thread_layout.setSpacing(ritmo)
        # Tras fijar ancho/visibilidad del panel, re-elide los títulos al nuevo
        # ancho disponible (recalculado en cada render y en cada resize).
        self._reelide_session_titles()


def _presence() -> QWidget:
    block = QWidget()
    block.setFixedWidth(_PRESENCE_WIDTH)  # una sola línea para la copy secundaria
    layout = QVBoxLayout(block)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setAlignment(Qt.AlignmentFlag.AlignHCenter)
    layout.setSpacing(14)
    ember = EmberIndicator(diameter=40)
    ember.set_state("serena")
    layout.addWidget(ember, 0, Qt.AlignmentFlag.AlignHCenter)
    cuenta = _plain("Cuéntame.", "emptyBody")
    cuenta.setWordWrap(False)  # copy corta: SIEMPRE en una línea
    cuenta.setAlignment(Qt.AlignmentFlag.AlignHCenter)
    layout.addWidget(cuenta)
    priv = _plain("Escribe cuando quieras.", "meta")
    priv.setWordWrap(False)
    priv.setAlignment(Qt.AlignmentFlag.AlignHCenter)
    layout.addWidget(priv)
    return block


def _offline_presence() -> QWidget:
    """Presencia serena sin conexión: brasa HUECA + «Sigo aquí.» (no invita a
    hablar)."""
    block = QWidget()
    block.setFixedWidth(_PRESENCE_WIDTH)
    layout = QVBoxLayout(block)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setAlignment(Qt.AlignmentFlag.AlignHCenter)
    layout.setSpacing(12)
    ember = EmberIndicator(diameter=40)
    ember.set_state("sin_conexion")  # contorno hueco
    layout.addWidget(ember, 0, Qt.AlignmentFlag.AlignHCenter)
    aqui = _plain("Sigo aquí.", "meta")
    aqui.setWordWrap(False)  # copy corta: en una línea
    aqui.setAlignment(Qt.AlignmentFlag.AlignHCenter)
    layout.addWidget(aqui)
    return block


def _thinking() -> QWidget:
    """Indicador «Pensando…» como un turno de ASUNA en formación: filete ember,
    brasa 24 y texto 14 secundario."""
    holder = QWidget()
    row = QHBoxLayout(holder)
    row.setContentsMargins(0, 0, 0, 0)
    bubble = QFrame()
    bubble.setObjectName("asunaThread")  # filete ember 2px
    inner = QHBoxLayout(bubble)
    inner.setContentsMargins(14, 8, 14, 8)
    inner.setSpacing(10)
    ember = EmberIndicator(diameter=24)
    ember.set_state("pensando")
    inner.addWidget(ember, 0, Qt.AlignmentFlag.AlignVCenter)
    inner.addWidget(_plain("Pensando…", "thinking"), 0)
    row.addWidget(bubble)
    row.addStretch(1)
    return holder
