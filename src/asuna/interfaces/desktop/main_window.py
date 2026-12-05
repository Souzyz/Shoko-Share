"""Ventana principal: riel adaptable + área de contenido apilada + brasa y chip
de proveedor. La restauración no se expone. Las cuatro superficies vivas
(Conversación, Recordatorios, Memoria y Estado) son vistas reales; app.py las
cablea a sus controladores tras el boot.
"""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QAction, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)


def decide_window_close(
    gate_mode: bool, tray_available: bool, session_end: bool = False
) -> str:
    """Política de cierre con ✕: 'hide' minimiza a la bandeja; 'quit' cierra el
    proceso de forma segura. Solo se minimiza cuando la app está corriendo Y la
    bandeja existe; en Gate o sin bandeja, se cierra (nunca un proceso
    invisible imposible de recuperar). Durante un fin de sesión de Windows
    (`session_end`) SIEMPRE cierra: jamás oculta a la bandeja un proceso que el
    sistema está a punto de terminar."""
    if session_end:
        return "quit"
    if gate_mode:
        return "quit"
    return "hide" if tray_available else "quit"

from asuna.identidad import NOMBRE_PERSONAJE
from asuna.interfaces.desktop.avatar_host import AvatarHost
from asuna.interfaces.desktop import motion
from asuna.interfaces.desktop.gate import GateView
from asuna.interfaces.desktop.resources import ResourceError, load_app_icon
from asuna.interfaces.desktop.theme import build_qss
from asuna.interfaces.desktop.views.conversation import ConversationView
from asuna.interfaces.desktop.views.memory import MemoryView
from asuna.interfaces.desktop.views.reminders import RemindersView
from asuna.interfaces.desktop.views.status import StatusView
from asuna.interfaces.desktop.views.today import TodayView
from asuna.interfaces.desktop.widgets import metricas
from asuna.interfaces.desktop.widgets.nav_rail import NavRail
from asuna.interfaces.presentation.dtos import TodayDTO

# Umbral ÚNICO (declarado en métricas): por debajo, el riel va en iconos y las
# superficies usan sus márgenes compactos. 900×600 cae aquí y es una resolución
# soportada, no una vista degradada.
_COLLAPSE_BELOW = metricas.COMPACTO


class MainWindow(QWidget):
    close_requested = Signal()
    area_changed = Signal(str)      # navegación a un área (para superficies vivas)
    window_hidden = Signal()        # minimizado u oculto (purga de contenido)
    window_shown = Signal()         # restaurado/mostrado (recarga si aplica)
    # Estado del icono ya MAPEADO ("normal"/"atencion"/"sin_conexion"). No es
    # una fuente nueva: relaya el estado que set_ember (la señal honesta
    # existente) aplicó a la ventana, para que QApplication y la bandeja se
    # mantengan coherentes sin routing propio. Solo se emite al CAMBIAR.
    icon_state_changed = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("root")
        self.setWindowTitle(NOMBRE_PERSONAJE)
        self.setMinimumSize(900, 600)
        self.setStyleSheet(build_qss())
        self._in_gate = False
        # Cierre DEFINITIVO ya autorizado (ver `permitir_cierre_definitivo`).
        # Mientras es False, `closeEvent` conserva su semántica de siempre.
        self._cierre_definitivo = False
        # Icono real de ASUNA (P6 normal, multirresolución). Cosmético:
        # si el paquete viniera roto, la ventana arranca igual (fail-open).
        self._icon_state = ""
        self._apply_window_icon("normal")

        # Nivel superior: [aplicación (riel+contenido), gate].
        self._top = QStackedWidget(self)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(self._top)

        # Página de aplicación.
        app_page = QWidget()
        app_page.setObjectName("appPage")
        app_layout = QHBoxLayout(app_page)
        app_layout.setContentsMargins(0, 0, 0, 0)
        app_layout.setSpacing(0)
        self.rail = NavRail()
        self.rail.area_selected.connect(self._on_area)
        app_layout.addWidget(self.rail)

        self._content = QStackedWidget()
        self._content.setObjectName("contentArea")
        self.today = TodayView()
        self.today.area_requested.connect(self._on_area)
        self.conversation = ConversationView()
        self.today.confirmation_session_requested.connect(self._review_confirmation)
        self.reminders = RemindersView()
        self.memory = MemoryView()
        self.estado = StatusView()
        self._content.addWidget(self.today)          # 0
        self._content.addWidget(self.conversation)   # 1
        self._content.addWidget(self.estado)         # 2 (Estado)
        self._content.addWidget(self.reminders)      # 3
        self._content.addWidget(self.memory)         # 4
        app_layout.addWidget(self._content, 1)
        self.avatar_host = AvatarHost()
        app_layout.addWidget(self.avatar_host)
        self._top.addWidget(app_page)                # 0

        # Página del Gate.
        self.gate = GateView()
        self._top.addWidget(self.gate)               # 1

        # Página de fallo seguro de arranque (sin claves, rutas ni contenido).
        self._failure = _failure_page(self._request_close)
        self._top.addWidget(self._failure)           # 2

        self._area_index = {
            "hoy": 0, "conversacion": 1,
            "recordatorios": 3, "memoria": 4, "estado": 2,
        }
        self._active_area = "hoy"
        self._install_shortcuts()
        self.reduced_motion_action = QAction("Reducir movimiento (esta sesión)", self)
        self.reduced_motion_action.setCheckable(True)
        self.reduced_motion_action.setChecked(motion.reduced_motion())
        self.reduced_motion_action.setShortcut(QKeySequence("Ctrl+Shift+M"))
        self.reduced_motion_action.toggled.connect(motion.set_reduced_motion)
        motion.changes().connect(self.reduced_motion_action.setChecked)
        self.addAction(self.reduced_motion_action)
        self.avatar_action = QAction("Mostrar avatar", self)
        self.avatar_action.setCheckable(True)
        self.avatar_action.setEnabled(False)  # solo después del boot/configuración
        self.avatar_action.setShortcut(QKeySequence("Ctrl+Shift+A"))
        self.addAction(self.avatar_action)
        self.companion_action = QAction("Modo compañía · flotante", self)
        self.companion_action.setCheckable(True)
        self.companion_action.setEnabled(False)
        self.companion_action.setShortcut(QKeySequence("Ctrl+Shift+F"))
        self.addAction(self.companion_action)
        self.display_action = QAction("Pantalla de Shoko…", self)
        self.display_action.setEnabled(False)
        self.display_action.setShortcut(QKeySequence("Ctrl+Shift+D"))
        self.display_action.setToolTip("Preparar una pantalla independiente para Shoko.")
        self.addAction(self.display_action)
        self.initiative_action = QAction("Sugerencias del día (esta sesión)", self)
        self.initiative_action.setCheckable(True)
        self.initiative_action.setEnabled(False)
        self.initiative_action.setShortcut(QKeySequence("Ctrl+Shift+I"))
        self.initiative_action.setToolTip("Un repaso de recordatorios reales tras cinco minutos sin conversar, de 9 a 22 h.")
        self.addAction(self.initiative_action)
        self.study_action = QAction("Mesa de estudio", self)
        self.study_action.setShortcut(QKeySequence("Ctrl+Shift+E"))
        self.study_action.setEnabled(False)
        self.study_action.triggered.connect(self._open_study)
        self.addAction(self.study_action)
        self.save_notes_action = QAction("Guardar apuntes…", self)
        self.save_notes_action.setEnabled(False)
        self.addAction(self.save_notes_action)
        self.conversation.study_requested.connect(self._open_study)
        self.conversation.install_options((
            self.study_action,
            self.save_notes_action,
            self.avatar_action, self.companion_action, self.display_action,
            self.initiative_action, self.reduced_motion_action,
        ))

    def _open_study(self) -> None:
        if self.study_action.isEnabled():
            self._on_area("conversacion")
            self.conversation.set_study_open(True)

    def current_area(self) -> str:
        return self._active_area

    def _review_confirmation(self, session_id: str) -> None:
        self._on_area("conversacion")
        self.conversation.session_selected.emit(session_id)

    def _activar(self, area: str) -> None:
        """Marca el área en el riel y retira de él las señales que la
        cabecera de Conversación ya muestra. Fuera de Conversación el riel se
        comporta exactamente como antes."""
        self._active_area = area
        self.rail.set_active(area)
        self.rail.set_collapsed(area == "conversacion" or metricas.riel_colapsado(self.width()))
        # El riel deja de repetir lo que la cabecera de Conversación muestra.
        # Quien decide la visibilidad final del chip es el propio riel: el
        # plegado a 900×600 también manda.
        self.rail.set_senales_visibles(area != "conversacion")

    # ---- API para escenas / app ----

    def set_provider(self, proveedor: str, disponibilidad: str) -> None:
        # UNA llamada, dos consumidores: el riel (resto de superficies) y la
        # cabecera de Conversación (UI-2). No hay segunda fuente de verdad.
        self.rail.chip.set_state(proveedor, disponibilidad)
        self.conversation.set_provider(proveedor, disponibilidad)

    def set_hands_ember(self, state: str | None) -> None:
        """Manos: estado de la tarea de PC activa (pensando/pausada/atencion)
        o None. Se combina con la brasa de la conversación en `set_ember`."""
        self._hands_ember = state
        self.set_ember(getattr(self, "_conv_ember", "serena"))

    def set_ember(self, state: str) -> None:
        # Fuente ÚNICA de la brasa: el riel y la brasa visible de Hoy se mantienen
        # coherentes ante los eventos de disponibilidad posteriores al boot. El
        # icono de la ventana/barra de tareas sigue la MISMA señal honesta (sin
        # routing nuevo): sin_conexion/atencion muestran su retrato; el resto,
        # el normal.
        self._conv_ember = state
        hands = getattr(self, "_hands_ember", None)
        if hands == "atencion" or (hands is not None and state == "serena"):
            # Una tarea de Manos en curso manda sobre «serena»; una decisión
            # pendiente del usuario manda sobre todo (no puede quedar escondida).
            state = hands
        self.rail.ember.set_state(state)
        self.today.set_ember_state(state)
        self.conversation.set_ember_state(state)
        if state in ("sin_conexion", "atencion"):
            self._apply_window_icon(state)
        else:
            self._apply_window_icon("normal")

    def icon_state(self) -> str:
        """Estado vigente del icono mapeado. Una bandeja instalada DESPUÉS del
        primer cambio lo consulta para adoptar el estado actual de inmediato.
        Si los assets fallaron (fail-open), reporta "normal"."""
        return self._icon_state or "normal"

    def _apply_window_icon(self, icon_state: str) -> None:
        # Solo cambia el QIcon cuando el estado mapeado cambia (sin churn en
        # renders repetidos). Cosmético y fail-open: un recurso ausente jamás
        # tumba la ventana ni filtra rutas (ResourceError ya es seguro).
        if icon_state == self._icon_state:
            return
        try:
            self.setWindowIcon(load_app_icon(icon_state))
        except ResourceError:
            return
        self._icon_state = icon_state
        self.icon_state_changed.emit(icon_state)

    def show_today(
        self, dto: TodayDTO, banner: str | None = None, ember: str | None = None
    ) -> None:
        # `ember=None` CONSERVA la brasa actual de Hoy: un render posterior no
        # revierte el estado que fijó un evento de disponibilidad. `set_ember`
        # sigue siendo la única fuente de los cambios posteriores; el boot y las
        # escenas que necesitan un estado inicial explícito lo pasan.
        self._in_gate = False
        self._top.setCurrentIndex(0)
        self._activar("hoy")
        self._content.setCurrentIndex(0)
        self.today.render(dto, banner=banner, ember=ember)

    def show_conversation(self, snapshot) -> None:  # noqa: ANN001
        """Muestra la vista de conversación con un `ConversationSnapshot`. La
        navegación (riel/índice) es responsabilidad de la ventana; el contenido
        lo dirige el snapshot."""
        self._in_gate = False
        self._top.setCurrentIndex(0)
        self._activar("conversacion")
        self._content.setCurrentIndex(1)
        self.conversation.render(snapshot)

    def show_reminders(self, snapshot) -> None:  # noqa: ANN001
        """Muestra la vista de Recordatorios con un `RemindersSnapshot` (para
        escenas de captura y navegación directa)."""
        self._in_gate = False
        self._top.setCurrentIndex(0)
        self._activar("recordatorios")
        self._content.setCurrentIndex(3)
        self._active_area = "recordatorios"
        self.reminders.render(snapshot)

    def show_memory(self, snapshot) -> None:  # noqa: ANN001
        """Muestra la vista de Memoria con un `MemorySnapshot` (para escenas de
        captura y navegación directa)."""
        self._in_gate = False
        self._top.setCurrentIndex(0)
        self._activar("memoria")
        self._content.setCurrentIndex(4)
        self._active_area = "memoria"
        self.memory.render(snapshot)

    def show_estado(self, snapshot) -> None:  # noqa: ANN001
        """Muestra la vista de Estado con un `StatusSnapshot` (para escenas de
        captura y navegación directa)."""
        self._in_gate = False
        self._top.setCurrentIndex(0)
        self._activar("estado")
        self._content.setCurrentIndex(2)
        self._active_area = "estado"
        self.estado.render(snapshot)

    def show_conversation_view(self) -> None:
        """Solo cambia la navegación a la conversación (sin re-renderizar); el
        controlador ya empujó snapshots a la vista."""
        self._in_gate = False
        self._top.setCurrentIndex(0)
        self._activar("conversacion")
        self._content.setCurrentIndex(1)

    def show_gate(self, reason: str = "key_missing") -> None:
        self._in_gate = True
        self.gate.set_reason(reason)
        self.gate.set_retry_enabled(True)
        self._top.setCurrentIndex(1)

    def show_boot_failure(self) -> None:
        """Pantalla de fallo seguro si el arranque falla de forma inesperada.
        Fuera del modo Gate para que ✕ cierre limpiamente."""
        self._in_gate = False
        self._top.setCurrentIndex(2)

    def is_gate_mode(self) -> bool:
        return self._in_gate or self._top.currentIndex() != 0

    # ---- Cierre ----

    def permitir_cierre_definitivo(self) -> None:
        """Autoriza el cierre REAL de la ventana. Lo activa quien coordina el
        apagado, JUSTO antes de `app.quit()` y solo tras completar la limpieza:
        desde aquí `closeEvent` acepta el evento y deja de pedir cierre.

        Sin este permiso, `app.quit()` pedía cerrar la ventana, `closeEvent`
        lo rechazaba y volvía a emitir `close_requested`, que reprogramaba otro
        cierre → bucle infinito (el proceso nunca salía)."""
        self._cierre_definitivo = True

    def cierre_definitivo_autorizado(self) -> bool:
        """Solo lectura del permiso (para pruebas y diagnóstico)."""
        return self._cierre_definitivo

    def closeEvent(self, event) -> None:  # noqa: ANN001
        # Cierre DEFINITIVO ya autorizado: acepta y NO vuelve a pedir nada.
        if self._cierre_definitivo:
            event.accept()
            return
        # Operación normal: no cierra por su cuenta; delega la decisión
        # (bandeja vs salir) a quien conoce la bandeja y el lifecycle.
        event.ignore()
        self._request_close()

    def _request_close(self) -> None:
        self.close_requested.emit()

    # ---- Navegación / adaptación ----

    def _on_area(self, key: str) -> None:
        self._activar(key)
        self._content.setCurrentIndex(self._area_index.get(key, 2))
        self._active_area = key
        self.area_changed.emit(key)

    def _install_shortcuts(self) -> None:
        areas = ("hoy", "conversacion", "recordatorios", "memoria", "estado")
        for i, key in enumerate(areas, start=1):
            QShortcut(
                QKeySequence(f"Ctrl+{i}"), self,
                activated=lambda k=key: self._on_area(k),
            )
        QShortcut(QKeySequence("Ctrl+K"), self,
                  activated=lambda: self._on_area("conversacion"))

    def resizeEvent(self, event) -> None:  # noqa: ANN001
        self.rail.set_collapsed(self._active_area == "conversacion" or metricas.riel_colapsado(self.width()))
        super().resizeEvent(event)

    def changeEvent(self, event) -> None:  # noqa: ANN001
        # Minimizar oculta el contenido sensible de las superficies vivas.
        from PySide6.QtCore import QEvent

        if event.type() == QEvent.Type.WindowStateChange:
            if self.isMinimized():
                self.window_hidden.emit()
            else:
                self.window_shown.emit()
        super().changeEvent(event)

    def hideEvent(self, event) -> None:  # noqa: ANN001
        self.window_hidden.emit()
        super().hideEvent(event)

    def showEvent(self, event) -> None:  # noqa: ANN001
        self.window_shown.emit()
        super().showEvent(event)


def _failure_page(on_close) -> QWidget:  # noqa: ANN001
    widget = QWidget()
    widget.setObjectName("failure")
    layout = QVBoxLayout(widget)
    layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
    layout.setSpacing(16)
    titulo = QLabel(f"No pude abrir {NOMBRE_PERSONAJE}.")
    titulo.setObjectName("gateTitle")
    titulo.setAlignment(Qt.AlignmentFlag.AlignHCenter)
    layout.addWidget(titulo)
    hint = QLabel(
        "Algo falló al arrancar. Cierra y vuelve a intentarlo; si persiste, "
        "revisa el diagnóstico."
    )
    hint.setObjectName("gateHint")
    hint.setWordWrap(True)
    hint.setFixedWidth(520)
    hint.setAlignment(Qt.AlignmentFlag.AlignHCenter)
    layout.addWidget(hint, alignment=Qt.AlignmentFlag.AlignHCenter)
    boton = QPushButton("Cerrar")
    boton.setObjectName("primary")
    boton.clicked.connect(on_close)
    layout.addWidget(boton, alignment=Qt.AlignmentFlag.AlignHCenter)
    return widget
