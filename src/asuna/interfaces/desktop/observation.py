"""Visible controls for the session's read-only window observation."""
from __future__ import annotations

from PySide6.QtCore import QObject, QSettings, Qt
from PySide6.QtGui import QAction, QGuiApplication
from PySide6.QtWidgets import QComboBox, QDialog, QFrame, QHBoxLayout, QVBoxLayout, QWidget

from asuna.interfaces.desktop.hands import _button, _label
from asuna.interfaces.desktop.theme import prepare_document_dialog
from asuna.config.locations import current_locations


def observation_settings():
    # Keep this with the active Shoko profile, shared by its launcher and desktop.
    path = (current_locations().data_dir / "desktop" / "observation.ini").resolve()
    return QSettings(str(path), QSettings.Format.IniFormat)


class ObservationBar(QFrame):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("observationBar")
        self.setAccessibleName("Observación de pantalla")
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 8, 0, 0)
        layout.setSpacing(10)
        self.label = _label("Pantalla · apagada", "meta")
        self.label.setMinimumWidth(0)
        self.label.setAccessibleName("Estado de observación")
        self.choose = _button("Observar…", "ghost", "Elegir la ventana que Shoko puede observar")
        self.stop = _button("Detener", "ghost", "Detener la observación de pantalla")
        self.stop.hide()
        layout.addWidget(self.label, 1)
        layout.addWidget(self.choose)
        layout.addWidget(self.stop)

    def apply(self, state):
        self.label.setText((f"Mirando · {state.title}\n{state.status} · {state.interpretation}" if state.active
                            else f"Pantalla · {state.status.lower()}"))
        self.label.setToolTip(state.title if state.active else "Elige una ventana para compartir su contexto con el chat.")
        self.choose.setText("Cambiar…" if state.active else "Observar…")
        self.stop.setVisible(state.active)


class ObservationOverlay(QWidget):
    def __init__(self):
        super().__init__(None, Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint
                         | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.WindowDoesNotAcceptFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        prepare_document_dialog(self)
        self.setAccessibleName("Shoko está observando una ventana")
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        frame = QFrame()
        frame.setObjectName("handsCard")
        row = QHBoxLayout(frame)
        row.setContentsMargins(14, 10, 10, 10)
        self.label = _label("", "statusLine")
        self.label.setMinimumWidth(0)
        self.stop = _button("Dejar de mirar", "ghost", "Dejar de observar la ventana")
        row.addWidget(self.label, 1)
        row.addWidget(self.stop)
        outer.addWidget(frame)
        self.setFixedWidth(470)

    def apply(self, state):
        if not state.active:
            self.hide()
            return
        self.label.setText(f"Shoko está mirando\n{state.title[:100]}\n{state.status} · {state.interpretation}")
        self.adjustSize()
        screen = QGuiApplication.primaryScreen()
        if screen is not None:
            geo = screen.availableGeometry()
            self.move(geo.right() - self.width() - 16, geo.bottom() - self.height() - 16)
        self.show()


class ObservationController(QObject):
    def __init__(self, window, facade, spawn, *, settings=None):
        super().__init__(window)
        self.window, self.facade, self.spawn = window, facade, spawn
        self.settings = settings if settings is not None else observation_settings()
        self.closed = False
        self.dialog = None
        self.session = getattr(window.conversation._ultimo_snapshot, "session_activa", None)
        self.bar = ObservationBar(window.conversation)
        window.conversation.install_observation_bar(self.bar)
        self.overlay = ObservationOverlay()
        self.bar.choose.clicked.connect(self.open_picker)
        self.bar.stop.clicked.connect(facade.observe_stop)
        self.overlay.stop.clicked.connect(facade.observe_stop)
        self.action = QAction("Dejar de observar la pantalla", window)
        self.action.triggered.connect(facade.observe_stop)
        window.observation_stop_action = self.action
        window.conversation.companion_snapshot.connect(self.on_snapshot)
        self.unsubscribe = facade.observe_subscribe(self.apply)
        self.bar.choose.setEnabled(bool(self.session))
        self.apply(facade.observation_state)

    def on_snapshot(self, snapshot):
        session = snapshot.session_activa
        if session != self.session:
            self.facade.observe_stop()
            if self.dialog is not None:
                self.dialog.close()
            self.session = session
        self.bar.choose.setEnabled(bool(session))

    def apply(self, state):
        if not self.closed:
            self.bar.apply(state)
            self.overlay.apply(state)
            self.action.setEnabled(state.active)

    def open_picker(self):
        if self.closed or not self.session:
            return
        if self.dialog is not None:
            self.dialog.raise_()
            return
        dialog = QDialog(self.window)
        self.dialog = dialog
        session = self.session
        dialog.setWindowTitle("Observar mientras conversamos")
        prepare_document_dialog(dialog)
        dialog.setMinimumWidth(440)
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(14)
        layout.addWidget(_label("Una ventana para mirar contigo", "surfaceTitle"))
        layout.addWidget(_label("Shoko seguirá los cambios de la ventana que elijas. Su texto visible podrá acompañar "
            "tus mensajes al proveedor del chat. Verás un indicador con «Dejar de mirar». "
            "Shoko no guarda las capturas.\n\n"
            "Se apaga al cambiar de conversación o cerrar Shoko. Para hacer cambios en la PC seguirá pidiéndote una tarea.",
            "threadBody"))
        combo = QComboBox()
        combo.setAccessibleName("Ventana para observar")
        combo.setMinimumHeight(36)
        combo.setMinimumContentsLength(25)
        combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        layout.addWidget(combo)
        interpretation = QComboBox()
        interpretation.setAccessibleName("Dónde interpretar las imágenes")
        interpretation.setMinimumHeight(36)
        interpretation.addItem("Local · en esta PC", False)
        if self.facade.remote_observation_available:
            interpretation.addItem("OpenAI · captura al preguntar", True)
        layout.addWidget(interpretation)
        disclosure = _label("Las imágenes se interpretan en tu PC cuando preguntas por ellas.", "meta")
        layout.addWidget(disclosure)
        status = _label("Buscando ventanas…", "meta")
        layout.addWidget(status)
        row = QHBoxLayout()
        refresh = _button("Actualizar", "ghost", "Actualizar las ventanas disponibles")
        start = _button("Observar esta ventana", "primary", "Activar observación de la ventana elegida")
        start.setEnabled(False)
        cancel = _button("Cancelar", "ghost", "Cancelar la selección de ventana")
        row.addWidget(refresh)
        row.addStretch(1)
        row.addWidget(cancel)
        row.addWidget(start)
        layout.addLayout(row)
        start.setAutoDefault(False)
        cancel.setAutoDefault(False)
        refresh.setAutoDefault(False)

        async def load():
            refresh.setEnabled(False)
            start.setEnabled(False)
            try:
                windows = await self.facade.observe_windows()
            except Exception:
                windows = ()
            if self.closed or self.dialog is not dialog or self.session != session:
                return
            combo.clear()
            for win in windows:
                combo.addItem((win.title or win.effective_process)[:160], win)
            combo.setCurrentIndex(-1)  # Enumerating is never choosing.
            status.setText("Elige una ventana." if windows else "No encontré ventanas disponibles. Abre una y pulsa Actualizar.")
            refresh.setEnabled(True)

        def activate():
            chosen = combo.currentData()
            if not self.closed and session == self.session and chosen is not None:
                remote = interpretation.currentData() is True
                self.facade.observe_start(session, chosen, allow_remote_images=remote)
                # Remember the provider choice, never a window or a live grant.
                self.settings.setValue("interpretation", "openai" if remote else "local")
                dialog.accept()

        def done(_):
            if self.dialog is dialog:
                self.dialog = None
            dialog.deleteLater()

        combo.currentIndexChanged.connect(lambda index: start.setEnabled(index >= 0))
        def interpretation_changed(_):
            remote = interpretation.currentData() is True
            disclosure.setText("Al preguntar por lo que ves, enviarás una captura de esta ventana a OpenAI. "
                "Tiene coste de API. No se envían imágenes automáticamente. "
                "El proveedor aplica su política de retención." if remote else
                "Las imágenes se interpretan en tu PC cuando preguntas por ellas.")
            disclosure.setText(disclosure.text() + "\nSe recuerda esta opción; siempre eliges la ventana que quieres observar.")
            start.setText("Observar con OpenAI" if remote else "Observar esta ventana")
            dialog.adjustSize()
        interpretation.currentIndexChanged.connect(interpretation_changed)
        preferred = self.settings.value("interpretation", "local")
        if self.facade.remote_observation_available and preferred == "openai":
            interpretation.setCurrentIndex(1)
        interpretation_changed(interpretation.currentIndex())
        refresh.clicked.connect(lambda: self.spawn(load()))
        start.clicked.connect(activate)
        cancel.clicked.connect(dialog.reject)
        dialog.finished.connect(done)
        dialog.show()
        self.spawn(load())

    async def aclose(self):
        self.closed = True
        self.facade.observe_stop()
        self.unsubscribe()
        self.overlay.close()
        self.overlay.deleteLater()
        if self.dialog is not None:
            self.dialog.close()
        self.action.setEnabled(False)
