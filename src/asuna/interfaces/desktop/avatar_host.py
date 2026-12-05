"""Host nativo Windows para NUESTRO Unity hijo; no busca avatares ajenos.

Unity -parentHWND delayed + SetParent, según el contrato del Standalone Player.
No se comparten textos ni se captura la pantalla. Fuera de Windows no se activa.
"""
import ctypes
import sys
from ctypes import wintypes
from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QApplication, QWidget


class AvatarHost(QWidget):
    embedded_changed = Signal(bool)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName('avatarHost')
        self.setAccessibleName('Avatar de Shoko')
        self.setAttribute(Qt.WidgetAttribute.WA_NativeWindow)
        self.setFixedWidth(320)
        self._hwnd = 0
        self._pid = 0
        self._api = None
        self.hide()

    @staticmethod
    def supported():
        return sys.platform == 'win32' and QApplication.platformName() == 'windows'

    def launch_arguments(self):
        if not self.supported():
            return []
        return ['-parentHWND', str(int(self.winId())), 'delayed']

    def _user32(self):
        if self._api is None:
            api = ctypes.WinDLL('user32', use_last_error=True)
            signatures = {
                'GetWindowThreadProcessId': ([wintypes.HWND, ctypes.POINTER(wintypes.DWORD)], wintypes.DWORD),
                'GetClassNameW': ([wintypes.HWND, wintypes.LPWSTR, ctypes.c_int], ctypes.c_int),
                'GetWindowLongPtrW': ([wintypes.HWND, ctypes.c_int], ctypes.c_ssize_t),
                'SetWindowLongPtrW': ([wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t], ctypes.c_ssize_t),
                'SetParent': ([wintypes.HWND, wintypes.HWND], wintypes.HWND),
                'GetParent': ([wintypes.HWND], wintypes.HWND),
                'GetClientRect': ([wintypes.HWND, ctypes.POINTER(wintypes.RECT)], wintypes.BOOL),
                'MoveWindow': ([wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.BOOL], wintypes.BOOL),
                'ShowWindow': ([wintypes.HWND, ctypes.c_int], wintypes.BOOL),
            }
            for name, (args, result) in signatures.items():
                fn = getattr(api, name); fn.argtypes = args; fn.restype = result
            self._api = api
        return self._api

    def _owned(self, hwnd, pid):
        actual = wintypes.DWORD()
        self._user32().GetWindowThreadProcessId(hwnd, ctypes.byref(actual))
        return pid > 0 and actual.value == pid

    def attach(self, pid: int) -> bool:
        if not self.supported() or pid <= 0:
            return False
        if self._hwnd:
            return self._owned(self._hwnd, pid)
        api = self._user32()
        found = []
        callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def visit(hwnd, _):
            if self._owned(hwnd, pid):
                name = ctypes.create_unicode_buffer(128)
                api.GetClassNameW(hwnd, name, 128)
                if name.value == 'UnityWndClass' and api.GetWindowLongPtrW(hwnd, -21) & 1:
                    found.append(hwnd)
            return True
        callback = callback_type(visit)
        api.EnumWindows.argtypes = [callback_type, wintypes.LPARAM]
        api.EnumWindows.restype = wintypes.BOOL
        api.EnumWindows(callback, 0)
        # Algunas versiones del Player aplican el padre antes de informar que
        # inicializaron gráficos. Esa ventana ya no aparece en EnumWindows.
        api.EnumChildWindows.argtypes = [wintypes.HWND, callback_type, wintypes.LPARAM]
        api.EnumChildWindows.restype = wintypes.BOOL
        api.EnumChildWindows(int(self.winId()), callback, 0)
        found = list(dict.fromkeys(found))
        if len(found) != 1:
            return False
        hwnd = found[0]
        if not self._owned(hwnd, pid):
            return False
        style = api.GetWindowLongPtrW(hwnd, -16)
        api.SetWindowLongPtrW(hwnd, -16, (style & ~(0x80000000 | 0x00C00000 | 0x00040000)) | 0x40000000)
        api.SetParent(hwnd, int(self.winId()))
        if api.GetParent(hwnd) != int(self.winId()):
            return False
        self._hwnd, self._pid = hwnd, pid
        self.show()
        self._resize_child()
        api.ShowWindow(hwnd, 5)
        self.embedded_changed.emit(True)
        return True

    def reset(self):
        # Solo tras terminar el proceso; no devolver una ventana viva al escritorio.
        self._hwnd = self._pid = 0
        self.hide()
        self.embedded_changed.emit(False)

    def _resize_child(self):
        if self._hwnd and self._owned(self._hwnd, self._pid):
            rect = wintypes.RECT()
            api = self._user32()
            if api.GetClientRect(int(self.winId()), ctypes.byref(rect)):
                api.MoveWindow(self._hwnd, 0, 0, max(1, rect.right), max(1, rect.bottom), True)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._resize_child()
