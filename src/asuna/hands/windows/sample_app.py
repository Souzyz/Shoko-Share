"""Aplicación de prueba oficial de Manos de Shoko (Win32 por ctypes puro).

Uso: ``python -m asuna.hands.windows.sample_app [--title TEXTO]``.

Ventana de clase `ShokoSampleApp`, consciente del DPI por monitor (atiende
`WM_DPICHANGED`), con:
- un STATIC «Texto» seguido de un EDIT multilínea (UI Automation lo nombra
  por la etiqueta anterior; con «Texto:» lo llamaría «Texto:», comprobado);
- un BUTTON «Contar» que actualiza la etiqueta «Caracteres: N», con N = la
  longitud (en caracteres) del texto del EDIT;
- un AUTOCHECKBOX «Listo».

Opciones solo para pruebas:
- `--password`: añade un EDIT «Usuario», un EDIT de contraseña «Clave»
  (ES_PASSWORD) y la etiqueta «Longitud de clave: N»; el bucle usa el gestor
  de diálogos, así que Tab mueve el foco entre controles.
- `--dpi-unaware`: la ventana NO es consciente del DPI (Windows la estira en
  monitores escalados), para probar la captura de ventanas virtualizadas.
- `--extra-buttons N`: botones de relleno para medir instantáneas grandes.

No escribe nada a disco y termina al cerrarse la ventana.
"""

from __future__ import annotations

import argparse
import ctypes
import os
import sys

from asuna.hands.windows import win32

CLASS_NAME = "ShokoSampleApp"
DEFAULT_TITLE = "Aplicación de prueba de Shoko"
LABEL_TEXT = "Texto"
EDIT_NAME, BUTTON_NAME, CHECK_NAME = "Texto", "Contar", "Listo"
COUNT_PREFIX = "Caracteres: "
USER_NAME, PASSWORD_NAME = "Usuario", "Clave"
PASSWORD_LENGTH_PREFIX = "Longitud de clave: "
ID_LABEL, ID_EDIT, ID_BUTTON, ID_COUNT, ID_CHECK = 100, 101, 102, 103, 104
ID_USER_LABEL, ID_USER, ID_PASSWORD_LABEL, ID_PASSWORD, ID_PASSWORD_LENGTH = 105, 106, 107, 108, 109
ID_EXTRA_BASE = 1000
ES_PASSWORD, ES_AUTOHSCROLL = 0x0020, 0x0080
EN_CHANGE = 0x0300
DPI_AWARENESS_CONTEXT_UNAWARE = -1

WS_OVERLAPPEDWINDOW = 0x00CF0000
WS_CHILD, WS_VISIBLE, WS_TABSTOP = 0x40000000, 0x10000000, 0x00010000
WS_VSCROLL, WS_BORDER = 0x00200000, 0x00800000
WS_EX_CLIENTEDGE = 0x00000200
ES_MULTILINE, ES_AUTOVSCROLL, ES_WANTRETURN = 0x0004, 0x0040, 0x1000
BS_PUSHBUTTON, BS_AUTOCHECKBOX = 0x0, 0x3
WM_CREATE, WM_DESTROY, WM_SIZE = 0x0001, 0x0002, 0x0005
WM_SETFONT, WM_COMMAND, WM_DPICHANGED = 0x0030, 0x0111, 0x02E0
BN_CLICKED = 0
CW_USEDEFAULT = -0x80000000
SW_SHOWNORMAL = 1
COLOR_WINDOW = 5
IDC_ARROW = 32512


class _SampleApi:
    def __init__(self) -> None:
        a = win32.api()
        u, g = a.user32, a.gdi32
        f = win32._fn
        H = win32.HANDLE
        self.a = a
        self.GetClientRect = f(u, "GetClientRect", win32.BOOL, win32.HWND, ctypes.POINTER(win32.RECT))
        self.SetWindowTextW = f(u, "SetWindowTextW", win32.BOOL, win32.HWND, ctypes.c_wchar_p)
        self.SendMessageW = f(u, "SendMessageW", win32.LRESULT, win32.HWND, win32.UINT, win32.WPARAM,
                              win32.LPARAM)
        self.MoveWindow = f(u, "MoveWindow", win32.BOOL, win32.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                            ctypes.c_int, win32.BOOL)
        self.UpdateWindow = f(u, "UpdateWindow", win32.BOOL, win32.HWND)
        self.GetDlgItem = f(u, "GetDlgItem", win32.HWND, win32.HWND, ctypes.c_int)
        self.IsDialogMessageW = f(u, "IsDialogMessageW", win32.BOOL, win32.HWND, ctypes.POINTER(win32.MSG))
        self.LoadCursorW = f(u, "LoadCursorW", H, H, ctypes.c_void_p)
        self.CreateFontW = f(g, "CreateFontW", H, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                             ctypes.c_int, win32.DWORD, win32.DWORD, win32.DWORD, win32.DWORD, win32.DWORD,
                             win32.DWORD, win32.DWORD, win32.DWORD, ctypes.c_wchar_p)


class SampleApp:
    """Ventana de prueba; toda su lógica corre en el hilo de la interfaz."""

    def __init__(self, title: str, extra_buttons: int = 0, password: bool = False) -> None:
        self.title = title
        self.extra_buttons = max(0, min(int(extra_buttons), 2000))
        self.password = bool(password)
        self.api = _SampleApi()
        self.hwnd = 0
        self.font = None
        self.children: dict[int, int] = {}
        self._wndproc = self.api.a.WNDPROC(self._proc)

    # --- utilidades -----------------------------------------------------------------

    def _scale(self, value: int) -> int:
        dpi = win32.window_dpi(self.hwnd) if self.hwnd else 96
        return int(round(value * dpi / 96.0))

    def _make_font(self, dpi: int) -> None:
        old = self.font
        height = -int(round(10 * dpi / 72.0))
        self.font = self.api.CreateFontW(height, 0, 0, 0, 400, 0, 0, 0, 1, 0, 0, 5, 0, "Segoe UI")
        for child in self.children.values():
            self.api.SendMessageW(child, WM_SETFONT, self.font or 0, 1)
        if old:
            self.api.a.DeleteObject(old)

    def _child(self, cls: str, text: str, style: int, ident: int, ex_style: int = 0) -> None:
        a = self.api.a
        hwnd = a.CreateWindowExW(ex_style, cls, text, WS_CHILD | WS_VISIBLE | style, 0, 0, 10, 10,
                                 self.hwnd, ident, a.GetModuleHandleW(None), None)
        self.children[ident] = int(hwnd or 0)

    def _layout(self) -> None:
        if not self.children:
            return
        client = win32.RECT()
        self.api.GetClientRect(self.hwnd, ctypes.byref(client))
        s = self._scale
        width = max(s(160), client.right - s(24))
        extra = s(96) if self.password else 0
        move = self.api.MoveWindow
        move(self.children[ID_LABEL], s(12), s(12), s(300), s(22), True)
        move(self.children[ID_EDIT], s(12), s(38), width, max(s(60), client.bottom - s(140) - extra), True)
        bottom = max(s(110), client.bottom - s(92) - extra)
        move(self.children[ID_BUTTON], s(12), bottom, s(110), s(32), True)
        move(self.children[ID_COUNT], s(134), bottom + s(6), s(260), s(24), True)
        move(self.children[ID_CHECK], s(12), bottom + s(44), s(200), s(26), True)
        if self.password:
            row1, row2 = bottom + s(76), bottom + s(106)
            move(self.children[ID_USER_LABEL], s(12), row1 + s(3), s(80), s(22), True)
            move(self.children[ID_USER], s(96), row1, s(200), s(24), True)
            move(self.children[ID_PASSWORD_LABEL], s(12), row2 + s(3), s(80), s(22), True)
            move(self.children[ID_PASSWORD], s(96), row2, s(200), s(24), True)
            move(self.children[ID_PASSWORD_LENGTH], s(306), row2 + s(3), s(220), s(22), True)
        columns = max(1, (client.right - s(12)) // s(64))
        for index in range(self.extra_buttons):
            row, col = divmod(index, columns)
            move(self.children[ID_EXTRA_BASE + index], s(12) + col * s(64), s(40) + row * s(18), s(60), s(16),
                 False)

    def edit_text(self) -> str:
        return win32.window_title(self.children[ID_EDIT], limit=1_000_000)

    # --- procedimiento de ventana ------------------------------------------------------

    def _proc(self, hwnd, msg, wparam, lparam):
        a = self.api.a
        try:
            if msg == WM_CREATE:
                self.hwnd = int(hwnd)
                # UI Automation conserva los dos puntos al nombrar el EDIT por su
                # etiqueta («Texto:»), así que la etiqueta va sin ellos para que
                # el campo se llame exactamente «Texto».
                self._child("STATIC", LABEL_TEXT, 0, ID_LABEL)
                self._child("EDIT", "", WS_TABSTOP | WS_VSCROLL | ES_MULTILINE | ES_AUTOVSCROLL | ES_WANTRETURN,
                            ID_EDIT, WS_EX_CLIENTEDGE)
                self._child("BUTTON", BUTTON_NAME, WS_TABSTOP | BS_PUSHBUTTON, ID_BUTTON)
                self._child("STATIC", f"{COUNT_PREFIX}0", 0, ID_COUNT)
                self._child("BUTTON", CHECK_NAME, WS_TABSTOP | BS_AUTOCHECKBOX, ID_CHECK)
                if self.password:  # solo para probar que Manos nunca escribe en contraseñas
                    self._child("STATIC", USER_NAME, 0, ID_USER_LABEL)
                    self._child("EDIT", "", WS_TABSTOP | ES_AUTOHSCROLL, ID_USER, WS_EX_CLIENTEDGE)
                    self._child("STATIC", PASSWORD_NAME, 0, ID_PASSWORD_LABEL)
                    self._child("EDIT", "", WS_TABSTOP | ES_AUTOHSCROLL | ES_PASSWORD, ID_PASSWORD,
                                WS_EX_CLIENTEDGE)
                    self._child("STATIC", f"{PASSWORD_LENGTH_PREFIX}0", 0, ID_PASSWORD_LENGTH)
                for index in range(self.extra_buttons):  # solo para medir instantáneas grandes
                    self._child("BUTTON", f"Extra {index + 1}", BS_PUSHBUTTON, ID_EXTRA_BASE + index)
                self._make_font(win32.window_dpi(self.hwnd))
                self._layout()
                return 0
            if msg == WM_SIZE:
                self._layout()
                return 0
            if msg == WM_COMMAND:
                ident, code = wparam & 0xFFFF, (wparam >> 16) & 0xFFFF
                if ident == ID_BUTTON and code == BN_CLICKED:
                    self.api.SetWindowTextW(self.children[ID_COUNT], f"{COUNT_PREFIX}{len(self.edit_text())}")
                    return 0
                if ident == ID_PASSWORD and code == EN_CHANGE and self.password:
                    # Solo la LONGITUD (del propio proceso): la prueba sabe si
                    # algo llegó al campo sin leer nunca la contraseña.
                    length = max(0, int(a.GetWindowTextLengthW(self.children[ID_PASSWORD])))
                    self.api.SetWindowTextW(self.children[ID_PASSWORD_LENGTH], f"{PASSWORD_LENGTH_PREFIX}{length}")
                    return 0
            if msg == WM_DPICHANGED:
                dpi = wparam & 0xFFFF
                suggested = win32.RECT.from_address(lparam)
                a.SetWindowPos(hwnd, None, suggested.left, suggested.top, suggested.right - suggested.left,
                               suggested.bottom - suggested.top, win32.SWP_NOZORDER | win32.SWP_NOACTIVATE)
                self._make_font(dpi)
                self._layout()
                return 0
            if msg == WM_DESTROY:
                if self.font:
                    a.DeleteObject(self.font)
                    self.font = None
                a.PostQuitMessage(0)
                return 0
        except Exception:
            pass
        return a.DefWindowProcW(hwnd, msg, wparam, lparam)

    def run(self) -> int:
        a = self.api.a
        hinst = a.GetModuleHandleW(None)
        wc = win32.WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(win32.WNDCLASSEXW)
        wc.lpfnWndProc = ctypes.cast(self._wndproc, ctypes.c_void_p).value
        wc.hInstance = hinst
        wc.hCursor = self.api.LoadCursorW(None, IDC_ARROW)
        wc.hbrBackground = COLOR_WINDOW + 1
        wc.lpszClassName = CLASS_NAME
        if not a.RegisterClassExW(ctypes.byref(wc)):
            return 3
        primary = win32.enum_monitors()
        dpi = next((m.dpi for m in primary if m.primary), 96)
        width, height = int(520 * dpi / 96), int((480 if self.password else 380) * dpi / 96)
        hwnd = a.CreateWindowExW(0, CLASS_NAME, self.title, WS_OVERLAPPEDWINDOW, CW_USEDEFAULT, CW_USEDEFAULT,
                                 width, height, None, None, hinst, None)
        if not hwnd:
            return 4
        a.ShowWindow(hwnd, SW_SHOWNORMAL)
        self.api.UpdateWindow(hwnd)
        msg = win32.MSG()
        while True:
            got = a.GetMessageW(ctypes.byref(msg), None, 0, 0)
            if got == 0 or got == -1:
                break
            if self.password and self.api.IsDialogMessageW(hwnd, ctypes.byref(msg)):
                continue  # Tab/Mayús+Tab entre controles, como en un formulario
            a.TranslateMessage(ctypes.byref(msg))
            a.DispatchMessageW(ctypes.byref(msg))
        a.UnregisterClassW(CLASS_NAME, hinst)
        return 0


def main(argv: list[str] | None = None) -> int:
    if os.name != "nt":
        sys.stderr.write("solo Windows\n")
        return 2
    parser = argparse.ArgumentParser(prog="asuna.hands.windows.sample_app")
    parser.add_argument("--title", default=DEFAULT_TITLE)
    parser.add_argument("--extra-buttons", type=int, default=0,
                        help="botones adicionales para medir instantáneas grandes (0 por defecto)")
    parser.add_argument("--password", action="store_true",
                        help="añade usuario y contraseña (solo pruebas)")
    parser.add_argument("--dpi-unaware", action="store_true",
                        help="ventana sin conciencia de DPI (solo pruebas de captura)")
    ns = parser.parse_args(argv)
    if ns.dpi_unaware:
        try:
            win32.api().SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_UNAWARE)
        except OSError:
            pass
    else:
        win32.set_dpi_awareness()
    title = ns.title[:200] if ns.title else DEFAULT_TITLE
    return SampleApp(title, ns.extra_buttons, ns.password).run()


if __name__ == "__main__":
    sys.exit(main())
