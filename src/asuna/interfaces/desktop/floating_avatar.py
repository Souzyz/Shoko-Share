"""Presentación Windows propia. Qt conserva el texto; Unity solo recibe estado visual.

No captura escritorio, no instala hooks globales ni controla ventanas ajenas.
La transparencia usa alpha/DWM, nunca un color tomado del vestuario.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import json
from pathlib import Path

from PySide6.QtCore import QMimeData, Qt, Signal
from PySide6.QtGui import QTextOption
from PySide6.QtWidgets import QApplication, QHBoxLayout, QLabel, QMenu, QPushButton, QTextEdit, QVBoxLayout, QWidget

from asuna.interfaces.desktop.avatar_host import AvatarHost
from asuna.interfaces.desktop.dedicated_display import AUTO_ARZOPA, ScreenSource, resolve_screen, screen_key, screen_label
from asuna.interfaces.desktop.controllers.conversation import ConversationState
from asuna.interfaces.desktop.theme import build_qss
from asuna.interfaces.desktop.views.chat_format import DocumentoSeguro, poblar
from asuna.interfaces.desktop.views.chat_math import selection_text


def supports_floating(executable: Path) -> bool:
    """Contrato de nuestra build, no deducido del nombre ni de otra instalación."""
    try:
        with executable.with_name('shoko-floating-v1.json').open('rb') as stream:
            raw = stream.read(129)
        if len(raw) > 128:
            return False
        value = json.loads(raw)
        return type(value) is dict and set(value) == {'version'} and type(value['version']) is int and value['version'] == 1
    except (OSError, ValueError):
        return False


class ResponseText(QTextEdit):
    def createMimeDataFromSelection(self):
        data = QMimeData()
        cursor = self.textCursor()
        data.setText(selection_text(self.document(), cursor.selectionStart(), cursor.selectionEnd()))
        return data

    def clear(self):
        self.setAccessibleDescription('')
        if isinstance(self.document(), DocumentoSeguro):
            self.document().math_objects.clear()
        super().clear()


class CompanionPanel(QWidget):
    open_chat = Signal()
    dock = Signal()
    dismiss = Signal()
    moved = Signal()
    interact = Signal(bool)

    def __init__(self):
        # Top-level independiente de la visibilidad de MainWindow, no otro chat.
        super().__init__(None, Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint)
        self.setObjectName('root')
        self.setWindowTitle('Shoko · compañía')
        self.setAccessibleName('Shoko, respuesta en modo compañía')
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setStyleSheet(build_qss() + '\n#companionCard { background:#211D27; border:1px solid #C7A5B7; border-radius:16px; } '
                           '#companionText { background:transparent; border:none; color:#F4EDE8; font-size:16px; } '
                           '#companionCard QPushButton { background:#3B303C; color:#F4EDE8; border:1px solid #C7A5B7; border-radius:7px; padding:3px; } '
                           '#companionCard QPushButton:hover, #companionCard QPushButton:checked { background:#574256; } '
                           '#companionCard QPushButton:focus { border:2px solid #F09C73; }')
        outer = QVBoxLayout(self); outer.setContentsMargins(4, 4, 4, 4)
        card = QWidget(); card.setObjectName('companionCard'); outer.addWidget(card)
        layout = QVBoxLayout(card); layout.setContentsMargins(14, 12, 14, 12)
        self.handle = QLabel('Shoko  ·  arrastra aquí'); self.handle.setTextFormat(Qt.TextFormat.PlainText)
        self.handle.setToolTip('Arrastra esta cabecera para mover a Shoko y su respuesta.')
        self.handle.mousePressEvent = self._drag
        layout.addWidget(self.handle)
        self.state = QLabel('Aquí estoy.'); self.state.setWordWrap(True)
        self.state.setTextFormat(Qt.TextFormat.PlainText); layout.addWidget(self.state)
        self.body = ResponseText(); self.body.setObjectName('companionText')
        self.body.setReadOnly(True); self.body.setAcceptRichText(False)
        self.body.setDocument(DocumentoSeguro(self.body))
        self.body.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self.body.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.body.setAccessibleName('Última respuesta de Shoko, desplazable')
        layout.addWidget(self.body, 1)
        row = QHBoxLayout(); layout.addLayout(row)
        for label, signal in [('Chat', self.open_chat), ('Acoplar', self.dock), ('Ocultar', self.dismiss)]:
            button = QPushButton(label); button.setMinimumHeight(32)
            button.clicked.connect(signal.emit); row.addWidget(button)
        self.interaction = QPushButton('Interactuar con Shoko'); self.interaction.setCheckable(True)
        self.interaction.setMinimumHeight(32)
        self.interaction.setToolTip('Al activar: clic para enfocar, arrastra para girar, rueda para zoom. C: ropa; F: rostro/cuerpo; espacio: pausa. Desactiva para dejar pasar los clics.')
        self.interaction.toggled.connect(self.interact.emit)
        placement = QHBoxLayout(); placement.addWidget(self.interaction, 1)
        self.screen_button = QPushButton('Pantalla'); self.screen_button.setMinimumHeight(32)
        self.screen_button.setAccessibleName('Elegir pantalla para Shoko flotante')
        self.screen_button.setToolTip('Mover a Shoko y su respuesta a otra pantalla.')
        placement.addWidget(self.screen_button); layout.addLayout(placement)
        self._system_move = False
        self._last_turn = None
        self.resize(350, 280)

    def _drag(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self.windowHandle():
            self.windowHandle().startSystemMove()

    def render(self, snapshot):
        if not self.isVisible():
            return
        turn = snapshot.turnos[-1] if snapshot.turnos else None
        if snapshot.estado in {ConversationState.CLOSED, ConversationState.CLOSING, ConversationState.LOADING_SESSION, ConversationState.INITIALIZING}:
            self.purge(); return
        if snapshot.pensando:
            self.purge(); self.state.setText('Preparando respuesta…'); return
        if snapshot.confirmacion is not None:
            self.purge(); self.state.setText('Revisa la propuesta en el chat antes de decidir.'); return
        if snapshot.aviso and (turn is None or turn.rol != 'assistant' or turn.guardado):
            self.purge(); self.state.setText(snapshot.aviso); return
        if turn is None or turn.rol != 'assistant':
            self.purge(); return
        self.state.setText('Respuesta' if turn.guardado else 'Respuesta · No guardado')
        self.state.setToolTip(snapshot.aviso or '')
        if turn != self._last_turn:
            poblar(self.body.document(), turn.texto, True)
            self.body.setAccessibleDescription(selection_text(self.body.document(), 0, self.body.document().characterCount()-1))
            self.body.verticalScrollBar().setValue(0)
            self._last_turn = turn  # misma referencia, no historial ni segunda copia

    def purge(self):
        self._last_turn = None
        self.body.clear(); self.state.setText('Aquí estoy.'); self.state.setToolTip('')

    def hideEvent(self, event):
        self.purge(); super().hideEvent(event)

    def closeEvent(self, event):
        self.purge(); self.dismiss.emit(); super().closeEvent(event)

    def moveEvent(self, event):
        super().moveEvent(event); self.moved.emit()

    def resizeEvent(self, event):
        super().resizeEvent(event); self.moved.emit()

    def nativeEvent(self, event_type, message):
        if event_type in (b'windows_generic_MSG', b'windows_dispatcher_MSG'):
            msg = wintypes.MSG.from_address(int(message))
            if msg.message == 0x0231:  # WM_ENTERSIZEMOVE, our panel only
                self._system_move = True
            elif msg.message == 0x0232:  # Clamp only after the native drag ends.
                self._system_move = False
                self.moved.emit()
        return super().nativeEvent(event_type, message)


class FloatingAvatarHost(AvatarHost):
    """Mismo protocolo de host, pero nunca llama SetParent. Solo nuestro PID."""
    def __init__(self, *, screen_source=None, preferred_target=None):
        super().__init__()
        self.panel = CompanionPanel()
        self.panel.moved.connect(self._place)
        self.panel.interact.connect(self._interaction)
        self._placing = False
        self.source = screen_source or ScreenSource(self)
        self.preferred_target = preferred_target or (lambda:AUTO_ARZOPA)
        self._target_key = None
        self.screen_menu = QMenu(self.panel)
        self.screen_menu.setStyleSheet(build_qss())
        self.panel.screen_button.setMenu(self.screen_menu)
        self.screen_menu.aboutToShow.connect(self._populate_screens)
        self.source.changed.connect(self._screens_changed)

    def launch_arguments(self):
        return ['--floating', '-force-d3d11', '-force-d3d11-bitblt-model']

    def attach(self, pid: int) -> bool:
        if not self.supported() or pid <= 0:
            return False
        if self._hwnd:
            return self._owned(self._hwnd, pid)
        api = self._user32()
        callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        found = []
        def visit(hwnd, _):
            if self._owned(hwnd, pid):
                name = ctypes.create_unicode_buffer(128); api.GetClassNameW(hwnd, name, 128)
                if name.value == 'UnityWndClass': found.append(hwnd)
            return True
        api.EnumWindows.argtypes = [callback_type, wintypes.LPARAM]
        api.EnumWindows.restype = wintypes.BOOL
        api.EnumWindows(callback_type(visit), 0)
        if len(found) != 1 or not self._owned(found[0], pid):
            return False
        hwnd = found[0]
        class Margins(ctypes.Structure):
            _fields_ = [(key, ctypes.c_int) for key in ('left', 'right', 'top', 'bottom')]
        dwm = ctypes.WinDLL('dwmapi', use_last_error=True)
        dwm.DwmExtendFrameIntoClientArea.argtypes = [wintypes.HWND, ctypes.POINTER(Margins)]
        dwm.DwmExtendFrameIntoClientArea.restype = ctypes.c_long
        if dwm.DwmExtendFrameIntoClientArea(hwnd, ctypes.byref(Margins(-1, -1, -1, -1))) != 0:
            return False
        self._hwnd, self._pid = hwnd, pid
        api.SetWindowLongPtrW(hwnd, -16, (api.GetWindowLongPtrW(hwnd, -16) & ~(0x00C00000 | 0x00040000)) | 0x80000000)
        self._interaction(self.panel.interaction.isChecked())
        self.place_on_screen(self.target_screen(), remember=False)
        self.embedded_changed.emit(True)  # conectado visualmente, no reparentado
        return True

    def _interaction(self, enabled):
        if not self._hwnd or not self._owned(self._hwnd, self._pid): return
        api = self._user32(); style = api.GetWindowLongPtrW(self._hwnd, -20)
        # El panel siempre recibe clics. El rectángulo transparente del Player
        # no debe tapar el escritorio por defecto. Recuperable desde el panel.
        style = (style & ~0x00040000) | 0x00000080 | 0x00080000
        api.SetWindowLongPtrW(self._hwnd, -20, style & ~0x20 if enabled else style | 0x20)
        api.SetLayeredWindowAttributes.argtypes = [wintypes.HWND, wintypes.DWORD, wintypes.BYTE, wintypes.DWORD]
        api.SetLayeredWindowAttributes.restype = wintypes.BOOL
        api.SetLayeredWindowAttributes(self._hwnd, 0, 255, 2)

    def target_screen(self):
        screens = tuple(self.source.screens())
        if self._target_key is not None:
            matches = [screen for screen in screens if screen_key(screen) == self._target_key]
            target = matches[0] if len(matches) == 1 else None
        else:
            target = resolve_screen(screens, self.source.primary(), self.preferred_target())
        return target or (self.source.primary() if self.source.primary() in screens else next(iter(screens), None))

    def _populate_screens(self):
        self.screen_menu.clear()
        target = self.target_screen()
        for screen in self.source.screens():
            action = self.screen_menu.addAction(screen_label(screen))
            action.setCheckable(True); action.setChecked(screen is target)
            action.triggered.connect(lambda checked=False, item=screen:self.place_on_screen(item))

    def place_on_screen(self, screen, *, remember=True):
        if screen is None or screen not in self.source.screens():
            return
        if remember:
            self._target_key = screen_key(screen)
        self._placing = True
        try:
            self.panel.winId()
            handle = self.panel.windowHandle()
            if handle is not None and screen in QApplication.screens():
                handle.setScreen(screen)
            available = screen.availableGeometry()
            self.panel.move(available.right()-self.panel.width()-19, available.top()+20)
            self.panel.show()
        finally:
            self._placing = False
        self._place()

    def _screens_changed(self):
        if not self._hwnd or not self._owned(self._hwnd, self._pid):
            return
        target = self.target_screen()
        if target is None:
            self.panel.hide(); self._user32().ShowWindow(self._hwnd, 0)
            return
        if not target.availableGeometry().contains(self.panel.frameGeometry()):
            self.place_on_screen(target, remember=False)
        else:
            self._place()

    def _place(self):
        if self._placing or not self._hwnd or not self._owned(self._hwnd, self._pid): return
        # Mantiene ambos rectángulos recuperables en la pantalla del panel.
        screens = tuple(self.source.screens())
        center = self.panel.frameGeometry().center()
        candidate = next((item for item in screens if item.geometry().contains(center)), None)
        target = candidate or self.target_screen()
        if target is None:
            return
        if candidate is not None and self.panel._system_move:
            self._target_key = screen_key(candidate)
        screen = target.availableGeometry()
        height = max(140, min(420, screen.height()-self.panel.height()-50))
        x, y = self.panel.x(), self.panel.y()
        if not self.panel._system_move:
            x = max(screen.left(), min(x, screen.right()-self.panel.width()+1))
            y = max(screen.top(), min(y, screen.bottom()-self.panel.height()-height+1))
        self._placing = True
        try:
            self.panel.move(x, y)
        finally:
            self._placing = False
        api = self._user32(); rect = wintypes.RECT()
        api.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        api.GetWindowRect.restype = wintypes.BOOL
        if not api.GetWindowRect(int(self.panel.winId()), ctypes.byref(rect)): return
        dpr = self.panel.devicePixelRatioF()
        api.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT]
        api.SetWindowPos.restype = wintypes.BOOL
        api.SetWindowPos(self._hwnd, -1, rect.left, rect.bottom, rect.right-rect.left, round(height*dpr), 0x0030 | 0x0040)

    def reset(self):
        self._hwnd = self._pid = 0
        self.panel.hide(); self.panel.purge()
        self.embedded_changed.emit(False)
