"""A separate room for the owned avatar, never a second chat or Player.

Qt screen geometry is in logical pixels. Windows owns rotation and DPI; the
native host sizes its child from GetClientRect, in physical pixels.
"""
from __future__ import annotations

import asyncio
import ctypes
from ctypes import wintypes
import hashlib
import json
import os
from enum import IntEnum

from PySide6.QtCore import QObject, QSettings, QSignalBlocker, Qt, Signal
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication, QComboBox, QDialog, QDialogButtonBox, QHBoxLayout,
    QLabel, QPushButton, QSizePolicy, QVBoxLayout, QWidget,
)

from asuna.core.avatar import AvatarCommand
from asuna.interfaces.desktop.avatar_host import AvatarHost
from asuna.interfaces.desktop.theme import build_qss, prepare_document_dialog


AUTO_ARZOPA = "auto-arzopa"
CAMERA_MESSAGE = 0x8534  # WM_APP + 0x534, closed cosmetic contract with our Player


class CameraControl(IntEnum):
    ZOOM_IN = 1
    ZOOM_OUT = 2
    MOVE_UP = 3
    MOVE_DOWN = 4
    CENTER = 5
    BODY = 6
    FACE = 7


def supports_dedicated(executable):
    return _supports_marker(executable, "shoko-display-v1.json")


def supports_camera(executable):
    return _supports_marker(executable, "shoko-camera-v1.json")


def _supports_marker(executable, filename):
    try:
        with executable.with_name(filename).open("rb") as stream:
            raw = stream.read(129)
        value = json.loads(raw) if len(raw) <= 128 else None
        return type(value) is dict and set(value) == {"version"} and type(value["version"]) is int and value["version"] == 1
    except (OSError, ValueError):
        return False


def _screen_field(screen, name):
    value = getattr(screen, name, lambda: "")()
    return str(value or "").strip()


def screen_key(screen):
    """Persist hardware identity where available, not the screen's index."""
    serial = _screen_field(screen, "serialNumber")
    parts = [_screen_field(screen, name) for name in ("manufacturer", "model")]
    parts.append(serial or _screen_field(screen, "name"))
    return hashlib.sha256("\0".join(parts).encode("utf-8")).hexdigest()


def screen_label(screen):
    model = _screen_field(screen, "model")
    name = _screen_field(screen, "name")
    size = screen.geometry().size()
    orientation = "vertical" if size.height() > size.width() else "horizontal"
    return f"{model or name or 'Pantalla'} · {size.width()} × {size.height()} · {orientation}"


def resolve_screen(screens, primary, target):
    """Never guess between identical displays, and never cover the primary."""
    external = [screen for screen in screens if screen is not primary]
    if target == AUTO_ARZOPA:
        candidates = [screen for screen in external if "arzopa" in " ".join(
            _screen_field(screen, field) for field in ("name", "manufacturer", "model")
        ).casefold()]
    else:
        candidates = [screen for screen in external if screen_key(screen) == target]
    return candidates[0] if len(candidates) == 1 else None


class ScreenSource(QObject):
    changed = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._screens = list(QApplication.screens())
        app = QApplication.instance()
        app.screenAdded.connect(self._added)
        app.screenRemoved.connect(self._removed)
        app.primaryScreenChanged.connect(self.changed.emit)
        for screen in self._screens:
            self._observe(screen)

    def _observe(self, screen):
        screen.geometryChanged.connect(self.changed.emit)
        screen.availableGeometryChanged.connect(self.changed.emit)

    def _added(self, screen):
        if screen not in self._screens:
            self._screens.append(screen)
            self._observe(screen)
        self.changed.emit()

    def _removed(self, screen):
        self._screens = [item for item in self._screens if item is not screen]
        self.changed.emit()  # hide before Qt moves orphan windows to primary

    def screens(self):
        return tuple(self._screens)

    def primary(self):
        return QApplication.primaryScreen()


class DedicatedAvatarHost(AvatarHost):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumWidth(0)
        self.setMaximumWidth(16777215)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

    def launch_arguments(self):
        return super().launch_arguments() + ["--dedicated-display"]

    def adjust_camera(self, control: CameraControl) -> bool:
        """Queue a finite cosmetic intent to the current, owned child only.

        A successful PostMessage means queued, not a claim that the camera has
        already moved. The actual frame is the user-visible result.
        """
        if (not isinstance(control, CameraControl) or not self.supported()
                or not self._hwnd or not self._owned(self._hwnd, self._pid)):
            return False
        api = self._user32()
        if api.GetParent(self._hwnd) != int(self.winId()):
            return False
        api.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        api.PostMessageW.restype = wintypes.BOOL
        return bool(api.PostMessageW(self._hwnd, CAMERA_MESSAGE, int(control), 0))


class DisplayWindow(QWidget):
    leave_requested = Signal()
    chat_requested = Signal()
    pause_requested = Signal()
    camera_requested = Signal(object)

    def __init__(self):
        super().__init__(None, Qt.WindowType.Window | Qt.WindowType.FramelessWindowHint)
        self.setObjectName("root")
        self.setWindowTitle("Pantalla de Shoko")
        self.setAccessibleName("Pantalla de Shoko")
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setStyleSheet(build_qss())
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.host = DedicatedAvatarHost(self)
        layout.addWidget(self.host, 1)
        self.camera_panel = QWidget(self)
        self.camera_panel.setObjectName("appPage")
        camera_layout = QVBoxLayout(self.camera_panel)
        camera_layout.setContentsMargins(16, 6, 16, 6)
        camera_layout.setSpacing(6)
        camera_row = QHBoxLayout()
        presets_row = QHBoxLayout()
        camera_layout.addLayout(camera_row)
        camera_layout.addLayout(presets_row)
        camera_row.setSpacing(8)
        presets_row.setSpacing(8)
        camera_row.addStretch(1)
        presets_row.addStretch(1)
        self.camera_buttons = {}
        camera_row.addWidget(QLabel("Zoom"))
        for control, text, accessible in (
            (CameraControl.ZOOM_OUT, "−", "Alejar a Shoko"),
            (CameraControl.ZOOM_IN, "+", "Acercar a Shoko"),
            (CameraControl.MOVE_UP, "↑", "Subir a Shoko"),
            (CameraControl.MOVE_DOWN, "↓", "Bajar a Shoko"),
            (CameraControl.CENTER, "Centrar", "Centrar a Shoko y restablecer el encuadre"),
            (CameraControl.BODY, "Cuerpo", "Ver a Shoko de cuerpo completo"),
            (CameraControl.FACE, "Rostro", "Ver el rostro de Shoko"),
        ):
            if control is CameraControl.MOVE_UP:
                camera_row.addSpacing(8)
                camera_row.addWidget(QLabel("Altura"))
            button = QPushButton(text)
            button.setObjectName("ghost")
            button.setMinimumHeight(36)
            button.setAccessibleName(accessible)
            button.setToolTip(accessible)
            button.clicked.connect(lambda checked=False, value=control:self.camera_requested.emit(value))
            (presets_row if control in (CameraControl.CENTER, CameraControl.BODY, CameraControl.FACE)
             else camera_row).addWidget(button)
            self.camera_buttons[control] = button
        camera_row.addStretch(1)
        presets_row.addStretch(1)
        self.camera_panel.hide()
        layout.addWidget(self.camera_panel)
        self.bar = QWidget(self)
        self.bar.setObjectName("appPage")
        row = QHBoxLayout(self.bar)
        row.setContentsMargins(16, 8, 16, 8)
        self.status = QLabel("Preparando a Shoko…")
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        self.status.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        row.addWidget(self.status, 1)
        self.chat = QPushButton("Chat")
        self.pause = QPushButton("Pausar")
        self.leave = QPushButton("Volver al chat")
        self.framing = QPushButton("Encuadre")
        self.framing.setObjectName("ghost")
        self.framing.setMinimumHeight(36)
        self.framing.setCheckable(True)
        self.framing.setEnabled(False)
        self.framing.setAccessibleName("Mostrar u ocultar los controles de encuadre")
        self.framing.setToolTip("Ajustar tamaño, altura y vista de Shoko sin salir de su pantalla.")
        self.framing.toggled.connect(self.camera_panel.setVisible)
        row.addWidget(self.framing)
        for button, signal in ((self.chat, self.chat_requested),
                               (self.pause, self.pause_requested),
                               (self.leave, self.leave_requested)):
            button.setObjectName("ghost")
            button.setMinimumHeight(36)
            button.clicked.connect(signal.emit)
            row.addWidget(button)
        self.chat.setAccessibleName("Abrir el chat en la pantalla principal")
        self.pause.setAccessibleName("Pausar o reanudar los movimientos de Shoko")
        self.pause.setEnabled(False)  # enabled only after a fresh Player receipt
        self.leave.setToolTip("Devuelve el avatar al chat. También puedes pulsar Escape.")
        self.leave.setAccessibleName("Salir de la pantalla de Shoko y volver al chat")
        layout.addWidget(self.bar)
        self._escape = QShortcut(QKeySequence("Escape"), self)
        self._escape.activated.connect(self.leave_requested.emit)
        self._target = None

    def present(self, screen):
        # Called only after the controller excludes the current primary.
        self._target = screen
        self.winId()
        handle = self.windowHandle()
        if handle is not None and handle.screen() is not screen:
            handle.setScreen(screen)
        self.setGeometry(screen.geometry())
        self.showFullScreen()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # The avatar itself identifies the narrow portrait surface. Keep its
        # essential controls reachable before the redundant connection label.
        self.status.setVisible(self.width() >= 900)

    def nativeEvent(self, event_type, message):
        # The owned Unity child forwards Escape to its Qt root window. This is
        # a local window message, with no global keyboard hook or interception.
        if os.name == "nt" and event_type in (b"windows_generic_MSG", b"windows_dispatcher_MSG"):
            msg = wintypes.MSG.from_address(int(message))
            if msg.message == 0x0100 and msg.wParam == 0x1B:
                self.leave_requested.emit()
                return True, 0
        return super().nativeEvent(event_type, message)

    def closeEvent(self, event):
        event.ignore()
        self.leave_requested.emit()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            event.accept()
            self.leave_requested.emit()
            return
        super().keyPressEvent(event)


class DisplayDialog(QDialog):
    def __init__(self, controller, parent):
        super().__init__(parent)
        self.setObjectName("root")
        self.setWindowTitle("Pantalla de Shoko")
        self.setMinimumWidth(420)
        self.setStyleSheet(build_qss())
        prepare_document_dialog(self)
        self.controller = controller
        layout = QVBoxLayout(self)
        title = QLabel("Un espacio para Shoko")
        title.setObjectName("sectionTitle")
        layout.addWidget(title)
        explanation = QLabel("El chat sigue en tu pantalla principal. Shoko se adapta al formato horizontal o vertical de la otra pantalla.")
        explanation.setWordWrap(True)
        layout.addWidget(explanation)
        self.screens = QComboBox()
        self.screens.setAccessibleName("Pantalla para Shoko")
        layout.addWidget(self.screens)
        self.message = QLabel()
        self.message.setTextFormat(Qt.TextFormat.PlainText)
        self.message.setWordWrap(True)
        layout.addWidget(self.message)
        help_text = QLabel("Al conectar el ARZOPA, elige «Extender» en Windows. La orientación también se cambia en Windows. Si se desconecta, Shoko vuelve al chat.")
        help_text.setWordWrap(True)
        layout.addWidget(help_text)
        buttons = QDialogButtonBox()
        self.use = buttons.addButton("Usar esta pantalla", QDialogButtonBox.ButtonRole.AcceptRole)
        self.dock = buttons.addButton("Solo en el chat", QDialogButtonBox.ButtonRole.ActionRole)
        buttons.addButton("Cerrar", QDialogButtonBox.ButtonRole.RejectRole)
        self.use.clicked.connect(self._use)
        self.dock.clicked.connect(self._dock)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        controller.source.changed.connect(self.refresh)
        self.refresh()

    def refresh(self):
        previous = self.screens.currentData() or self.controller.target
        self.screens.clear()
        self.screens.addItem("ARZOPA · al conectarla", AUTO_ARZOPA)
        for screen in self.controller.source.screens():
            if screen is not self.controller.source.primary():
                self.screens.addItem(screen_label(screen), screen_key(screen))
        index = self.screens.findData(previous)
        if index < 0:
            self.screens.addItem("Pantalla elegida · desconectada", previous)
            index = self.screens.count() - 1
        self.screens.setCurrentIndex(index)
        self.message.setText(self.controller.description())

    def _use(self):
        self.controller.configure(True, self.screens.currentData())
        self.accept()

    def _dock(self):
        self.controller.configure(False, self.controller.target)
        self.accept()


class DisplayController(QObject):
    """Routes presentation using the companion's one sequential child owner."""
    def __init__(self, main_window, companion, *, settings=None, source=None):
        super().__init__(companion)
        self.main_window = main_window
        self.companion = companion
        self.settings = settings if settings is not None else QSettings("Shoko", "Display")
        self.source = source if source is not None else ScreenSource(self)
        self.window = DisplayWindow()
        self.target = str(self.settings.value("screen", AUTO_ARZOPA))
        if self.target != AUTO_ARZOPA and (len(self.target) != 64 or any(c not in "0123456789abcdef" for c in self.target)):
            self.target = AUTO_ARZOPA
        self.enabled = self.settings.value("enabled", False, type=bool)
        if os.environ.get("ASUNA_AVATAR_DISPLAY") == "arzopa":
            self.enabled = True
        self._suspended = False
        self._closed = False
        self._pause_task = None
        self.dialog = None
        self.window.leave_requested.connect(self.leave)
        self.window.chat_requested.connect(self.show_chat)
        self.window.pause_requested.connect(self.pause)
        self.window.camera_requested.connect(self.adjust_camera)
        self._camera_supported = supports_camera(companion.executable)
        self.window.host.embedded_changed.connect(main_window.conversation.set_companion_visible)
        self.window.host.embedded_changed.connect(self._embedded)
        companion.running_changed.connect(self._running_changed)
        companion.status_changed.connect(self.window.status.setText)
        companion.synced.connect(self._sync_pause)
        self.source.changed.connect(self.reconcile)

    def _selected(self):
        return resolve_screen(self.source.screens(), self.source.primary(), self.target)

    def description(self):
        screen = self._selected()
        if self.enabled and screen is not None:
            return f"Preparada: {screen_label(screen)}."
        if self.enabled:
            return "Preparada para conectarse. Mientras tanto, Shoko sigue en el chat."
        return "Ahora Shoko aparece en el chat. Puedes preparar su pantalla aunque todavía no esté conectada."

    def prepare_start(self):
        self._suspended = False
        if self._closed or self.companion.running:
            return
        screen = self._selected() if self.enabled else None
        if screen is not None:
            self.companion.host = self.window.host
            self.window.present(screen)
        elif self.companion.host is self.window.host:
            self.companion.host = self.companion._dock_host
            self.window.hide()

    def configure(self, enabled, target):
        self.enabled, self.target = bool(enabled), target
        self._suspended = False
        self.settings.setValue("enabled", self.enabled)
        self.settings.setValue("screen", self.target)
        self.settings.sync()
        action = self.main_window.companion_action
        blocker = QSignalBlocker(action)
        action.setChecked(False)
        del blocker
        if not self.enabled:
            self.window.hide()
            self.companion.set_host(self.companion._dock_host)
            return
        self.reconcile()

    def leave_for_other_mode(self):
        self.enabled = False
        self.settings.setValue("enabled", False)
        self.window.hide()

    def reconcile(self):
        if self._closed or self._suspended:
            return
        screen = self._selected() if self.enabled else None
        if screen is None:
            self.window.hide()
            if self.companion.host is self.window.host or self.companion._requested_host is self.window.host:
                self.companion.set_host(self.companion._dock_host)
            return
        self.window.present(screen)
        self.companion.set_host(self.window.host)

    def _running_changed(self, running):
        if not running and not self.companion._restart_requested:
            self._suspended = True
            self.window.hide()

    def _embedded(self, embedded):
        if not embedded:
            self.window.framing.setEnabled(False)
            self.window.framing.setChecked(False)
        if embedded:
            self._sync_pause()

    def adjust_camera(self, control):
        if (self._closed or not self._camera_supported
                or self.companion.host is not self.window.host
                or not self.companion.running or self.companion._stopping):
            return
        if not self.window.host.adjust_camera(control):
            self.window.status.setText("No pude enviar el ajuste de encuadre. Espera a que Shoko esté conectada.")

    def _sync_pause(self):
        state = self.companion.snapshot()
        self.window.pause.setEnabled(state is not None and self._pause_task is None)
        self.window.pause.setText("Reanudar" if state is not None and state.paused else "Pausar")
        self.window.framing.setEnabled(self._camera_supported and state is not None
            and self.companion.host is self.window.host)

    def pause(self):
        state = self.companion.snapshot()
        if state is None or self._pause_task is not None or self._closed:
            return
        command = AvatarCommand.REANUDAR if state.paused else AvatarCommand.PAUSAR
        async def apply():
            try:
                receipt = await self.companion.execute(command)
                if receipt.outcome != "applied":
                    self.window.status.setText("No pude confirmar el cambio. Puedes intentarlo de nuevo.")
            finally:
                self._pause_task = None
                self._sync_pause()
        self.window.pause.setEnabled(False)
        self._pause_task = asyncio.create_task(apply())

    def show_chat(self):
        self.main_window.showNormal()
        primary = self.source.primary()
        if primary is not None and self.main_window.screen() is not primary:
            area = primary.availableGeometry()
            self.main_window.move(area.topLeft())
        self.main_window._on_area("conversacion")
        self.main_window.raise_()
        self.main_window.activateWindow()

    def leave(self):
        self.configure(False, self.target)
        self.show_chat()

    def open_settings(self):
        if self.dialog is None:
            self.dialog = DisplayDialog(self, self.main_window)
        self.dialog.refresh()
        self.dialog.show()
        self.dialog.raise_()
        self.dialog.activateWindow()

    def close(self):
        self._closed = True
        self.window.hide()
        if self.dialog is not None:
            self.dialog.hide()
        if self._pause_task is not None:
            self._pause_task.cancel()
