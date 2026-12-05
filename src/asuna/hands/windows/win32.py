"""Enlaces Win32 por ctypes puro para el anfitrión de escritorio de Manos.

El módulo se importa en cualquier plataforma: las estructuras usan tipos de
tamaño fijo y las DLL se cargan de forma perezosa en `api()`, que falla
cerrado con `unavailable_platform` fuera de Windows. Las funciones puras
(acordes de teclas, orden de monitores, compensación de bordes invisibles,
normalización de coordenadas y árbol de procesos) no tocan Win32 y se prueban
en cualquier sistema.

Reglas: nada de este módulo registra ni imprime títulos, textos ni rutas; toda
entrada inyectada lleva `dwExtraInfo = INJECT_TAG` para que el guardián la
distinga de la del usuario.
"""

from __future__ import annotations

import ctypes
import ntpath
import os
import struct
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Callable, Iterable, Sequence

from asuna.hands.models import HandsError, Rect
from asuna.hands.windows.protocol import INJECT_TAG

# --- Tipos de tamaño fijo (válidos en x64; en Linux solo se definen) --------

BOOL = ctypes.c_int
UINT = ctypes.c_uint32
DWORD = ctypes.c_uint32
LONG = ctypes.c_int32
WORD = ctypes.c_uint16
ULONG_PTR = ctypes.c_size_t
WPARAM = ctypes.c_size_t
LPARAM = ctypes.c_ssize_t
LRESULT = ctypes.c_ssize_t
HANDLE = ctypes.c_void_p
HWND = ctypes.c_void_p

# --- Constantes -------------------------------------------------------------

GW_OWNER = 4
GA_PARENT, GA_ROOT, GA_ROOTOWNER = 1, 2, 3
GWL_STYLE, GWL_EXSTYLE = -16, -20
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_APPWINDOW = 0x00040000
SW_MAXIMIZE, SW_MINIMIZE, SW_RESTORE = 3, 6, 9
SWP_NOSIZE, SWP_NOMOVE, SWP_NOZORDER = 0x1, 0x2, 0x4
SWP_NOACTIVATE, SWP_NOOWNERZORDER = 0x10, 0x200
MONITOR_DEFAULTTONEAREST = 2
MONITORINFOF_PRIMARY = 1
MDT_EFFECTIVE_DPI = 0
DWMWA_EXTENDED_FRAME_BOUNDS = 9
DWMWA_CLOAKED = 14
PROCESS_TERMINATE = 0x0001
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
SYNCHRONIZE = 0x00100000
TH32CS_SNAPPROCESS = 0x2
WAIT_OBJECT_0 = 0
INFINITE = 0xFFFFFFFF
INPUT_MOUSE, INPUT_KEYBOARD = 0, 1
KEYEVENTF_EXTENDEDKEY, KEYEVENTF_KEYUP, KEYEVENTF_UNICODE = 0x1, 0x2, 0x4
MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP = 0x0002, 0x0004
MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP = 0x0008, 0x0010
MOUSEEVENTF_VIRTUALDESK = 0x4000
MOUSEEVENTF_ABSOLUTE = 0x8000
SM_SWAPBUTTON = 23
SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN = 76, 77
SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN = 78, 79
WM_CLOSE = 0x0010
WM_QUIT = 0x0012
WM_DISPLAYCHANGE = 0x007E
WM_HOTKEY = 0x0312
DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
VK_RETURN, VK_TAB, VK_SHIFT, VK_CONTROL, VK_MENU = 0x0D, 0x09, 0x10, 0x11, 0x12
VK_END, VK_LWIN, VK_RWIN = 0x23, 0x5B, 0x5C
ERROR_ACCESS_DENIED = 5

# --- Estructuras ------------------------------------------------------------


class POINT(ctypes.Structure):
    _fields_ = [("x", LONG), ("y", LONG)]


class RECT(ctypes.Structure):
    _fields_ = [("left", LONG), ("top", LONG), ("right", LONG), ("bottom", LONG)]

    def to_rect(self) -> Rect:
        return Rect(int(self.left), int(self.top), int(self.right), int(self.bottom))


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", LONG), ("dy", LONG), ("mouseData", DWORD), ("dwFlags", DWORD),
                ("time", DWORD), ("dwExtraInfo", ULONG_PTR)]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", WORD), ("wScan", WORD), ("dwFlags", DWORD), ("time", DWORD),
                ("dwExtraInfo", ULONG_PTR)]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", DWORD), ("wParamL", WORD), ("wParamH", WORD)]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", DWORD), ("u", _INPUTUNION)]


class MONITORINFOEXW(ctypes.Structure):
    _fields_ = [("cbSize", DWORD), ("rcMonitor", RECT), ("rcWork", RECT), ("dwFlags", DWORD),
                ("szDevice", ctypes.c_wchar * 32)]


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [("dwSize", DWORD), ("cntUsage", DWORD), ("th32ProcessID", DWORD),
                ("th32DefaultHeapID", ULONG_PTR), ("th32ModuleID", DWORD), ("cntThreads", DWORD),
                ("th32ParentProcessID", DWORD), ("pcPriClassBase", LONG), ("dwFlags", DWORD),
                ("szExeFile", ctypes.c_wchar * 260)]


class FILETIME(ctypes.Structure):
    _fields_ = [("lo", DWORD), ("hi", DWORD)]


class MSG(ctypes.Structure):
    _fields_ = [("hwnd", HWND), ("message", UINT), ("wParam", WPARAM), ("lParam", LPARAM),
                ("time", DWORD), ("pt", POINT), ("lPrivate", DWORD)]


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [("vkCode", DWORD), ("scanCode", DWORD), ("flags", DWORD), ("time", DWORD),
                ("dwExtraInfo", ULONG_PTR)]


class MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [("pt", POINT), ("mouseData", DWORD), ("flags", DWORD), ("time", DWORD),
                ("dwExtraInfo", ULONG_PTR)]


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [("cbSize", UINT), ("style", UINT), ("lpfnWndProc", ctypes.c_void_p),
                ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int), ("hInstance", HANDLE),
                ("hIcon", HANDLE), ("hCursor", HANDLE), ("hbrBackground", HANDLE),
                ("lpszMenuName", ctypes.c_wchar_p), ("lpszClassName", ctypes.c_wchar_p),
                ("hIconSm", HANDLE)]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", DWORD), ("biWidth", LONG), ("biHeight", LONG), ("biPlanes", WORD),
                ("biBitCount", WORD), ("biCompression", DWORD), ("biSizeImage", DWORD),
                ("biXPelsPerMeter", LONG), ("biYPelsPerMeter", LONG), ("biClrUsed", DWORD),
                ("biClrImportant", DWORD)]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", DWORD * 1)]


# --- Carga perezosa de la API ----------------------------------------------


def _fn(dll, name: str, restype, *argtypes):
    func = getattr(dll, name)
    func.restype = restype
    func.argtypes = list(argtypes)
    return func


class _Api:
    """DLL y prototipos con argtypes/restype correctos para 64 bits."""

    def __init__(self) -> None:
        u = ctypes.WinDLL("user32", use_last_error=True)
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        g = ctypes.WinDLL("gdi32", use_last_error=True)
        d = ctypes.WinDLL("dwmapi", use_last_error=True)
        s = ctypes.WinDLL("shcore", use_last_error=True)
        self.user32, self.kernel32, self.gdi32, self.dwmapi, self.shcore = u, k, g, d, s
        P = ctypes.POINTER
        self.WNDENUMPROC = ctypes.WINFUNCTYPE(BOOL, HWND, LPARAM)
        self.MONITORENUMPROC = ctypes.WINFUNCTYPE(BOOL, HANDLE, HANDLE, P(RECT), LPARAM)
        self.HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, WPARAM, LPARAM)
        self.WNDPROC = ctypes.WINFUNCTYPE(LRESULT, HWND, UINT, WPARAM, LPARAM)

        # DPI
        self.SetProcessDpiAwarenessContext = _fn(u, "SetProcessDpiAwarenessContext", BOOL, HANDLE)
        self.GetThreadDpiAwarenessContext = _fn(u, "GetThreadDpiAwarenessContext", HANDLE)
        self.AreDpiAwarenessContextsEqual = _fn(u, "AreDpiAwarenessContextsEqual", BOOL, HANDLE, HANDLE)
        self.GetAwarenessFromDpiAwarenessContext = _fn(
            u, "GetAwarenessFromDpiAwarenessContext", ctypes.c_int, HANDLE)
        self.GetDpiForWindow = _fn(u, "GetDpiForWindow", UINT, HWND)
        self.GetWindowDpiAwarenessContext = _fn(u, "GetWindowDpiAwarenessContext", HANDLE, HWND)
        self.SetProcessDpiAwareness = _fn(s, "SetProcessDpiAwareness", LONG, ctypes.c_int)
        self.GetDpiForMonitor = _fn(s, "GetDpiForMonitor", LONG, HANDLE, ctypes.c_int, P(UINT), P(UINT))

        # Ventanas
        self.EnumWindows = _fn(u, "EnumWindows", BOOL, self.WNDENUMPROC, LPARAM)
        self.IsWindow = _fn(u, "IsWindow", BOOL, HWND)
        self.IsWindowVisible = _fn(u, "IsWindowVisible", BOOL, HWND)
        self.IsIconic = _fn(u, "IsIconic", BOOL, HWND)
        self.IsZoomed = _fn(u, "IsZoomed", BOOL, HWND)
        self.IsHungAppWindow = _fn(u, "IsHungAppWindow", BOOL, HWND)
        self.GetWindow = _fn(u, "GetWindow", HWND, HWND, UINT)
        self.GetAncestor = _fn(u, "GetAncestor", HWND, HWND, UINT)
        self.GetWindowLongPtrW = _fn(u, "GetWindowLongPtrW", ctypes.c_ssize_t, HWND, ctypes.c_int)
        self.GetWindowTextLengthW = _fn(u, "GetWindowTextLengthW", ctypes.c_int, HWND)
        self.GetWindowTextW = _fn(u, "GetWindowTextW", ctypes.c_int, HWND, ctypes.c_wchar_p, ctypes.c_int)
        self.GetClassNameW = _fn(u, "GetClassNameW", ctypes.c_int, HWND, ctypes.c_wchar_p, ctypes.c_int)
        self.GetWindowRect = _fn(u, "GetWindowRect", BOOL, HWND, P(RECT))
        self.GetWindowThreadProcessId = _fn(u, "GetWindowThreadProcessId", DWORD, HWND, P(DWORD))
        self.GetForegroundWindow = _fn(u, "GetForegroundWindow", HWND)
        self.SetForegroundWindow = _fn(u, "SetForegroundWindow", BOOL, HWND)
        self.BringWindowToTop = _fn(u, "BringWindowToTop", BOOL, HWND)
        self.ShowWindow = _fn(u, "ShowWindow", BOOL, HWND, ctypes.c_int)
        self.SetWindowPos = _fn(u, "SetWindowPos", BOOL, HWND, HWND, ctypes.c_int, ctypes.c_int,
                                ctypes.c_int, ctypes.c_int, UINT)
        self.PostMessageW = _fn(u, "PostMessageW", BOOL, HWND, UINT, WPARAM, LPARAM)
        self.AttachThreadInput = _fn(u, "AttachThreadInput", BOOL, DWORD, DWORD, BOOL)
        self.GetShellWindow = _fn(u, "GetShellWindow", HWND)
        self.GetDesktopWindow = _fn(u, "GetDesktopWindow", HWND)
        self.WindowFromPoint = _fn(u, "WindowFromPoint", HWND, POINT)
        self.FindWindowExW = _fn(u, "FindWindowExW", HWND, HWND, HWND, ctypes.c_wchar_p, ctypes.c_wchar_p)

        # Monitores
        self.MonitorFromWindow = _fn(u, "MonitorFromWindow", HANDLE, HWND, DWORD)
        self.MonitorFromRect = _fn(u, "MonitorFromRect", HANDLE, P(RECT), DWORD)
        self.EnumDisplayMonitors = _fn(u, "EnumDisplayMonitors", BOOL, HANDLE, P(RECT),
                                       self.MONITORENUMPROC, LPARAM)
        self.GetMonitorInfoW = _fn(u, "GetMonitorInfoW", BOOL, HANDLE, P(MONITORINFOEXW))
        self.GetSystemMetrics = _fn(u, "GetSystemMetrics", ctypes.c_int, ctypes.c_int)

        # Entrada
        self.SendInput = _fn(u, "SendInput", UINT, UINT, P(INPUT), ctypes.c_int)
        self.GetCursorPos = _fn(u, "GetCursorPos", BOOL, P(POINT))
        self.GetAsyncKeyState = _fn(u, "GetAsyncKeyState", ctypes.c_short, ctypes.c_int)
        self.MapVirtualKeyW = _fn(u, "MapVirtualKeyW", UINT, UINT, UINT)
        self.RegisterHotKey = _fn(u, "RegisterHotKey", BOOL, HWND, ctypes.c_int, UINT, UINT)
        self.UnregisterHotKey = _fn(u, "UnregisterHotKey", BOOL, HWND, ctypes.c_int)
        self.SetWindowsHookExW = _fn(u, "SetWindowsHookExW", HANDLE, ctypes.c_int, self.HOOKPROC,
                                     HANDLE, DWORD)
        self.UnhookWindowsHookEx = _fn(u, "UnhookWindowsHookEx", BOOL, HANDLE)
        self.CallNextHookEx = _fn(u, "CallNextHookEx", LRESULT, HANDLE, ctypes.c_int, WPARAM, LPARAM)

        # Mensajes y clases
        self.GetMessageW = _fn(u, "GetMessageW", BOOL, P(MSG), HWND, UINT, UINT)
        self.PeekMessageW = _fn(u, "PeekMessageW", BOOL, P(MSG), HWND, UINT, UINT, UINT)
        self.TranslateMessage = _fn(u, "TranslateMessage", BOOL, P(MSG))
        self.DispatchMessageW = _fn(u, "DispatchMessageW", LRESULT, P(MSG))
        self.PostThreadMessageW = _fn(u, "PostThreadMessageW", BOOL, DWORD, UINT, WPARAM, LPARAM)
        self.PostQuitMessage = _fn(u, "PostQuitMessage", None, ctypes.c_int)
        self.RegisterClassExW = _fn(u, "RegisterClassExW", WORD, P(WNDCLASSEXW))
        self.UnregisterClassW = _fn(u, "UnregisterClassW", BOOL, ctypes.c_wchar_p, HANDLE)
        self.CreateWindowExW = _fn(u, "CreateWindowExW", HWND, DWORD, ctypes.c_wchar_p, ctypes.c_wchar_p,
                                   DWORD, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                   HWND, HANDLE, HANDLE, ctypes.c_void_p)
        self.DestroyWindow = _fn(u, "DestroyWindow", BOOL, HWND)
        self.DefWindowProcW = _fn(u, "DefWindowProcW", LRESULT, HWND, UINT, WPARAM, LPARAM)

        # GDI y captura
        self.GetDC = _fn(u, "GetDC", HANDLE, HWND)
        self.ReleaseDC = _fn(u, "ReleaseDC", ctypes.c_int, HWND, HANDLE)
        self.PrintWindow = _fn(u, "PrintWindow", BOOL, HWND, HANDLE, UINT)
        self.CreateCompatibleDC = _fn(g, "CreateCompatibleDC", HANDLE, HANDLE)
        self.DeleteDC = _fn(g, "DeleteDC", BOOL, HANDLE)
        self.CreateDIBSection = _fn(g, "CreateDIBSection", HANDLE, HANDLE, P(BITMAPINFO), UINT,
                                    P(ctypes.c_void_p), HANDLE, DWORD)
        self.SelectObject = _fn(g, "SelectObject", HANDLE, HANDLE, HANDLE)
        self.DeleteObject = _fn(g, "DeleteObject", BOOL, HANDLE)
        self.BitBlt = _fn(g, "BitBlt", BOOL, HANDLE, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                          ctypes.c_int, HANDLE, ctypes.c_int, ctypes.c_int, DWORD)
        self.StretchBlt = _fn(g, "StretchBlt", BOOL, HANDLE, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                              ctypes.c_int, HANDLE, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                              ctypes.c_int, DWORD)
        self.SetStretchBltMode = _fn(g, "SetStretchBltMode", ctypes.c_int, HANDLE, ctypes.c_int)
        self.SetBrushOrgEx = _fn(g, "SetBrushOrgEx", BOOL, HANDLE, ctypes.c_int, ctypes.c_int, P(POINT))
        self.GdiFlush = _fn(g, "GdiFlush", BOOL)

        # DWM
        self.DwmGetWindowAttribute = _fn(d, "DwmGetWindowAttribute", LONG, HWND, DWORD,
                                         ctypes.c_void_p, DWORD)

        # Procesos e hilos
        self.OpenProcess = _fn(k, "OpenProcess", HANDLE, DWORD, BOOL, DWORD)
        self.CloseHandle = _fn(k, "CloseHandle", BOOL, HANDLE)
        self.TerminateProcess = _fn(k, "TerminateProcess", BOOL, HANDLE, UINT)
        self.WaitForSingleObject = _fn(k, "WaitForSingleObject", DWORD, HANDLE, DWORD)
        self.QueryFullProcessImageNameW = _fn(k, "QueryFullProcessImageNameW", BOOL, HANDLE, DWORD,
                                              ctypes.c_wchar_p, P(DWORD))
        self.GetProcessTimes = _fn(k, "GetProcessTimes", BOOL, HANDLE, P(FILETIME), P(FILETIME),
                                   P(FILETIME), P(FILETIME))
        self.CreateToolhelp32Snapshot = _fn(k, "CreateToolhelp32Snapshot", HANDLE, DWORD, DWORD)
        self.Process32FirstW = _fn(k, "Process32FirstW", BOOL, HANDLE, P(PROCESSENTRY32W))
        self.Process32NextW = _fn(k, "Process32NextW", BOOL, HANDLE, P(PROCESSENTRY32W))
        self.GetCurrentThreadId = _fn(k, "GetCurrentThreadId", DWORD)
        self.GetCurrentProcessId = _fn(k, "GetCurrentProcessId", DWORD)
        self.GetModuleHandleW = _fn(k, "GetModuleHandleW", HANDLE, ctypes.c_wchar_p)


_API: _Api | None = None
_API_LOCK = threading.Lock()


def available() -> bool:
    return os.name == "nt"


def api() -> _Api:
    """API Win32 cargada una sola vez; fuera de Windows falla cerrado."""
    global _API
    if os.name != "nt":
        raise HandsError("unavailable_platform", "Manos de escritorio solo existe en Windows")
    if _API is None:
        with _API_LOCK:
            if _API is None:
                _API = _Api()
    return _API


# --- Funciones puras: acordes de teclas ------------------------------------

MODIFIER_ORDER: tuple[str, ...] = ("ctrl", "alt", "shift", "win")
_MOD_ALIASES: dict[str, str] = {
    "ctrl": "ctrl", "control": "ctrl", "ctl": "ctrl",
    "alt": "alt",
    "shift": "shift",
    "win": "win", "windows": "win", "meta": "win", "super": "win",
}
MOD_VK: dict[str, int] = {"ctrl": VK_CONTROL, "alt": VK_MENU, "shift": VK_SHIFT, "win": VK_LWIN}
MOD_HOTKEY_FLAGS: dict[str, int] = {"alt": 0x1, "ctrl": 0x2, "shift": 0x4, "win": 0x8}
MOD_NOREPEAT = 0x4000

# nombre canónico → (vk, tecla extendida)
_KEYS: dict[str, tuple[int, bool]] = {
    "enter": (0x0D, False), "tab": (0x09, False), "esc": (0x1B, False), "space": (0x20, False),
    "backspace": (0x08, False), "delete": (0x2E, True), "insert": (0x2D, True),
    "home": (0x24, True), "end": (0x23, True), "pageup": (0x21, True), "pagedown": (0x22, True),
    "up": (0x26, True), "down": (0x28, True), "left": (0x25, True), "right": (0x27, True),
    "printscreen": (0x2C, True), "apps": (0x5D, True), "pause": (0x13, False),
    "capslock": (0x14, False), "numlock": (0x90, True), "scrolllock": (0x91, False),
    "comma": (0xBC, False), "period": (0xBE, False), "minus": (0xBD, False), "plus": (0xBB, False),
    "semicolon": (0xBA, False), "slash": (0xBF, False), "backslash": (0xDC, False),
    "backquote": (0xC0, False), "bracketleft": (0xDB, False), "bracketright": (0xDD, False),
    "quote": (0xDE, False),
    "multiply": (0x6A, False), "add": (0x6B, False), "subtract": (0x6D, False),
    "decimal": (0x6E, False), "divide": (0x6F, True),
    "volumemute": (0xAD, True), "volumedown": (0xAE, True), "volumeup": (0xAF, True),
    "medianext": (0xB0, True), "mediaprev": (0xB1, True), "mediastop": (0xB2, True),
    "mediaplaypause": (0xB3, True),
    "browserback": (0xA6, True), "browserforward": (0xA7, True), "browserrefresh": (0xA8, True),
}
for _i in range(1, 25):
    _KEYS[f"f{_i}"] = (0x70 + _i - 1, False)
for _i in range(10):
    _KEYS[str(_i)] = (0x30 + _i, False)
    _KEYS[f"numpad{_i}"] = (0x60 + _i, False)
for _c in "abcdefghijklmnopqrstuvwxyz":
    _KEYS[_c] = (ord(_c.upper()), False)

_KEY_ALIASES: dict[str, str] = {
    "return": "enter", "escape": "esc", "del": "delete", "ins": "insert",
    "pgup": "pageup", "pgdn": "pagedown", "prtsc": "printscreen", "contextmenu": "apps",
    "arrowup": "up", "arrowdown": "down", "arrowleft": "left", "arrowright": "right",
}


@dataclass(frozen=True)
class Chord:
    """Acorde de teclado ya validado (modificadores en orden canónico)."""

    mods: tuple[str, ...]
    key: str
    vk: int
    extended: bool

    @property
    def canonical(self) -> str:
        return "+".join((*self.mods, self.key))

    @property
    def hotkey_mods(self) -> int:
        flags = 0
        for mod in self.mods:
            flags |= MOD_HOTKEY_FLAGS[mod]
        return flags


def parse_chord(text: object) -> Chord:
    """«ctrl+shift+s», «enter», «f5», «alt+f4», «win+up» → `Chord`.

    Falla con `invalid_args` ante tokens desconocidos, repetidos, vacíos o
    varias teclas no modificadoras. Un modificador solo («win») es válido."""
    if not isinstance(text, str) or not text.strip() or len(text) > 64:
        raise HandsError("invalid_args", "acorde de teclas inválido")
    parts = [p.strip().lower() for p in text.split("+")]
    if any(not p for p in parts):
        raise HandsError("invalid_args", "acorde de teclas inválido")
    mods: set[str] = set()
    key: str | None = None
    for part in parts:
        mod = _MOD_ALIASES.get(part)
        if mod is not None:
            if mod in mods:
                raise HandsError("invalid_args", "modificador repetido en el acorde")
            mods.add(mod)
            continue
        name = _KEY_ALIASES.get(part, part)
        if name not in _KEYS or key is not None:
            raise HandsError("invalid_args", "tecla desconocida o repetida en el acorde")
        key = name
    if key is None:
        if len(mods) != 1:
            raise HandsError("invalid_args", "el acorde necesita una tecla")
        only = mods.pop()
        return Chord((), only, MOD_VK[only], only == "win")
    vk, extended = _KEYS[key]
    return Chord(tuple(m for m in MODIFIER_ORDER if m in mods), key, vk, extended)


def chord_denial(chord: Chord, stop_chord: Chord | None = None) -> str | None:
    """Motivo cerrado por el que un acorde nunca se envía, o None.

    Además de la parada, la atención segura y el bloqueo, el anfitrión niega
    (defensa en profundidad; la política del núcleo ya los niega) los atajos
    globales que sacan la entrada de la ventana objetivo: la tecla Windows y
    sus atajos, el cambio de tarea y el menú Inicio/Administrador de tareas."""
    if stop_chord is not None and chord.canonical == stop_chord.canonical:
        return "stop_hotkey"
    if "ctrl" in chord.mods and "alt" in chord.mods and chord.key in ("delete", "decimal"):
        return "secure_attention"
    if "win" in chord.mods and chord.key == "l":
        return "lock_workstation"
    if "win" in chord.mods or chord.key == "win":
        return "global_shortcut"
    if chord.key == "tab" and "alt" in chord.mods:
        return "global_shortcut"  # alt+tab, ctrl+alt+tab
    if chord.key == "esc" and ("ctrl" in chord.mods or "alt" in chord.mods):
        return "global_shortcut"  # ctrl+esc, ctrl+shift+esc, alt+esc
    return None


def chord_sequence(chord: Chord) -> list[tuple[int, bool, bool]]:
    """Secuencia (vk, soltar, extendida): modificadores, tecla y liberación inversa."""
    downs = [(MOD_VK[m], False, m == "win") for m in chord.mods]
    downs.append((chord.vk, False, chord.extended))
    ups = [(vk, True, ext) for (vk, _up, ext) in reversed(downs)]
    return downs + ups


# --- Funciones puras: geometría ---------------------------------------------


def order_monitors(raw: Sequence) -> list:
    """Orden de índices: 1 = principal; el resto por (left, top) desde 2.

    `raw` son objetos con `.primary` y `.rect`; devuelve la lista ordenada
    (posición + 1 = índice)."""
    primary = [m for m in raw if m.primary][:1]
    others = sorted((m for m in raw if not primary or m is not primary[0]),
                    key=lambda m: (m.rect.left, m.rect.top))
    return primary + others


def frame_margins(window: Rect, frame: Rect) -> tuple[int, int, int, int]:
    """Bordes invisibles de DWM: (izq, arriba, der, abajo), nunca negativos."""
    return (max(0, frame.left - window.left), max(0, frame.top - window.top),
            max(0, window.right - frame.right), max(0, window.bottom - frame.bottom))


def window_rect_for_frame(target_frame: Rect, margins: tuple[int, int, int, int]) -> Rect:
    """Rectángulo de ventana que deja el marco visible en `target_frame`."""
    left, top, right, bottom = margins
    return Rect(target_frame.left - left, target_frame.top - top,
                target_frame.right + right, target_frame.bottom + bottom)


def centered_in(width: int, height: int, work: Rect) -> Rect:
    """Tamaño acotado al área de trabajo y centrado en ella."""
    w = max(1, min(width, work.width))
    h = max(1, min(height, work.height))
    left = work.left + (work.width - w) // 2
    top = work.top + (work.height - h) // 2
    return Rect(left, top, left + w, top + h)


def rect_close(a: Rect, b: Rect, tolerance: int) -> bool:
    return (abs(a.left - b.left) <= tolerance and abs(a.top - b.top) <= tolerance
            and abs(a.right - b.right) <= tolerance and abs(a.bottom - b.bottom) <= tolerance)


def rect_within(inner: Rect, outer: Rect, tolerance: int = 0) -> bool:
    return (inner.left >= outer.left - tolerance and inner.top >= outer.top - tolerance
            and inner.right <= outer.right + tolerance and inner.bottom <= outer.bottom + tolerance)


def intersection_area(a: Rect, b: Rect) -> int:
    w = min(a.right, b.right) - max(a.left, b.left)
    h = min(a.bottom, b.bottom) - max(a.top, b.top)
    return w * h if w > 0 and h > 0 else 0


def normalize_absolute(x: int, y: int, virtual: Rect) -> tuple[int, int]:
    """Píxel físico → coordenadas 0..65535 sobre el escritorio virtual.

    Se toma el centro del intervalo normalizado que el sistema proyecta sobre
    ese píxel (`floor(n * tamaño / 65536) == desplazamiento`)."""
    def one(value: int, origin: int, size: int) -> int:
        if size <= 1:
            return 0
        offset = min(max(value - origin, 0), size - 1)
        return max(0, min(65535, ((2 * offset + 1) * 65536) // (2 * size)))

    return one(x, virtual.left, virtual.width), one(y, virtual.top, virtual.height)


# --- Funciones puras: árbol de procesos ---------------------------------------


def descendants(roots: Iterable[int], parents: dict[int, int], *,
                stop_at: Iterable[int] = (),
                created: Callable[[int], int | None] | None = None,
                unknown_ok: bool = True) -> set[int]:
    """Descendientes (sin incluir las raíces) según el mapa pid → ppid.

    `stop_at` corta la rama (ni el pid ni sus hijos entran). Con `created`, un
    hijo solo cuenta si nació después que su padre (defensa contra ppid
    reutilizados); si una hora no se conoce decide `unknown_ok`."""
    children: dict[int, list[int]] = {}
    for pid, ppid in parents.items():
        if pid in (0, 4) or pid == ppid:
            continue
        children.setdefault(ppid, []).append(pid)
    blocked = set(stop_at)
    out: set[int] = set()
    queue = deque(r for r in roots if r not in (0, 4))
    seen = set(queue)
    while queue:
        parent = queue.popleft()
        for child in children.get(parent, ()):
            if child in seen or child in blocked:
                continue
            if created is not None:
                pt, ct = created(parent), created(child)
                if pt is None or ct is None:
                    if not unknown_ok:
                        continue
                elif ct < pt:
                    continue
            seen.add(child)
            out.add(child)
            queue.append(child)
    return out


# --- DPI --------------------------------------------------------------------


def set_dpi_awareness() -> str:
    """Declara el proceso «per-monitor aware v2» (o v1 como respaldo)."""
    a = api()
    try:
        a.SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2)
    except OSError:
        pass
    if dpi_awareness() != "per_monitor_v2":
        try:
            a.SetProcessDpiAwareness(2)
        except OSError:
            pass
    return dpi_awareness()


def dpi_awareness() -> str:
    a = api()
    ctx = a.GetThreadDpiAwarenessContext()
    if a.AreDpiAwarenessContextsEqual(ctx, DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2):
        return "per_monitor_v2"
    level = a.GetAwarenessFromDpiAwarenessContext(ctx)
    return {0: "unaware", 1: "system", 2: "per_monitor"}.get(level, "unknown")


# --- Ventanas ---------------------------------------------------------------


def enum_top_windows() -> list[int]:
    """HWND de nivel superior en orden Z (el primero es el de arriba)."""
    a = api()
    out: list[int] = []

    def _cb(hwnd, _lparam):
        if hwnd:
            out.append(int(hwnd))
        return True

    proc = a.WNDENUMPROC(_cb)
    a.EnumWindows(proc, 0)
    return out


def is_window(hwnd: int) -> bool:
    return bool(hwnd) and bool(api().IsWindow(hwnd))


def window_pid(hwnd: int) -> int:
    pid = DWORD(0)
    api().GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return int(pid.value)


def window_thread(hwnd: int) -> int:
    return int(api().GetWindowThreadProcessId(hwnd, None))


def window_title(hwnd: int, limit: int = 512) -> str:
    a = api()
    length = a.GetWindowTextLengthW(hwnd)
    if length <= 0:
        return ""
    length = min(length, limit)
    buf = ctypes.create_unicode_buffer(length + 1)
    a.GetWindowTextW(hwnd, buf, length + 1)
    return buf.value


def window_class(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(257)
    count = api().GetClassNameW(hwnd, buf, 257)
    return buf.value if count > 0 else ""


def window_rect(hwnd: int) -> Rect | None:
    rect = RECT()
    if not api().GetWindowRect(hwnd, ctypes.byref(rect)):
        return None
    return rect.to_rect()


def frame_rect(hwnd: int) -> Rect | None:
    """Marco visible (DWMWA_EXTENDED_FRAME_BOUNDS); respaldo: GetWindowRect."""
    rect = RECT()
    hr = api().DwmGetWindowAttribute(hwnd, DWMWA_EXTENDED_FRAME_BOUNDS, ctypes.byref(rect),
                                     ctypes.sizeof(rect))
    if hr == 0 and rect.right > rect.left and rect.bottom > rect.top:
        return rect.to_rect()
    return window_rect(hwnd)


def is_cloaked(hwnd: int) -> bool:
    value = DWORD(0)
    hr = api().DwmGetWindowAttribute(hwnd, DWMWA_CLOAKED, ctypes.byref(value), ctypes.sizeof(value))
    return hr == 0 and value.value != 0


def ex_style(hwnd: int) -> int:
    return int(api().GetWindowLongPtrW(hwnd, GWL_EXSTYLE)) & 0xFFFFFFFF


def owner(hwnd: int) -> int:
    return int(api().GetWindow(hwnd, GW_OWNER) or 0)


def ancestor(hwnd: int, flag: int) -> int:
    return int(api().GetAncestor(hwnd, flag) or 0)


def is_visible(hwnd: int) -> bool:
    return bool(api().IsWindowVisible(hwnd))


def is_minimized(hwnd: int) -> bool:
    return bool(api().IsIconic(hwnd))


def is_maximized(hwnd: int) -> bool:
    return bool(api().IsZoomed(hwnd))


def is_hung(hwnd: int) -> bool:
    return bool(api().IsHungAppWindow(hwnd))


def window_dpi(hwnd: int) -> int:
    return int(api().GetDpiForWindow(hwnd) or 96)


def window_dpi_awareness(hwnd: int) -> int:
    """Conciencia de DPI de la ventana: 0 sin conciencia, 1 de sistema,
    2 por monitor; -1 si no se sabe."""
    a = api()
    ctx = a.GetWindowDpiAwarenessContext(hwnd)
    if not ctx:
        return -1
    return int(a.GetAwarenessFromDpiAwarenessContext(ctx))


def monitor_dpi(hmon: int) -> int:
    dpi_x, dpi_y = UINT(96), UINT(96)
    if not hmon or api().GetDpiForMonitor(hmon, MDT_EFFECTIVE_DPI, ctypes.byref(dpi_x), ctypes.byref(dpi_y)) != 0:
        return 96
    return int(dpi_x.value) or 96


def logical_render_scale(awareness: int, window_dpi_value: int, monitor_dpi_value: int) -> float:
    """Escala con la que una ventana SIN conciencia por monitor se pinta a sí
    misma respecto de sus píxeles físicos (1.0 si no está virtualizada).

    Windows estira el contenido de esas ventanas al mostrarlas, pero
    `PrintWindow` devuelve el dibujo sin estirar: ocupa la esquina superior
    izquierda con el tamaño lógico (físico × escala)."""
    if awareness not in (0, 1) or window_dpi_value <= 0 or monitor_dpi_value <= 0:
        return 1.0
    scale = window_dpi_value / float(monitor_dpi_value)
    return 1.0 if abs(scale - 1.0) < 0.01 else scale


APP_FRAME_CLASS = "ApplicationFrameWindow"
CORE_WINDOW_CLASS = "Windows.UI.Core.CoreWindow"


def hosted_app_window(hwnd: int, class_name: str | None = None) -> int:
    """CoreWindow hija de un marco compartido de ApplicationFrameHost (apps
    de la Tienda), o 0. Esa hija es del proceso que de verdad pinta la app."""
    if class_name is None:
        class_name = window_class(hwnd)
    if class_name != APP_FRAME_CLASS:
        return 0
    return find_child(hwnd, CORE_WINDOW_CLASS)


def foreground_window() -> int:
    return int(api().GetForegroundWindow() or 0)


def foreground_root() -> int:
    """Raíz (GA_ROOT) de la ventana en primer plano, o 0."""
    fg = foreground_window()
    if not fg:
        return 0
    return ancestor(fg, GA_ROOT) or fg


def is_foreground_strict(hwnd: int) -> bool:
    """La raíz de la ventana en primer plano es exactamente `hwnd`."""
    return foreground_root() == hwnd


def is_foreground_loose(hwnd: int) -> bool:
    """`hwnd` o su raíz/raíz propietaria están en primer plano (diálogos propios)."""
    fg = foreground_window()
    if not fg:
        return False
    return hwnd in (fg, ancestor(fg, GA_ROOT), ancestor(fg, GA_ROOTOWNER))


def shell_windows() -> set[int]:
    a = api()
    return {int(a.GetShellWindow() or 0), int(a.GetDesktopWindow() or 0)} - {0}


def window_from_point(x: int, y: int) -> int:
    return int(api().WindowFromPoint(POINT(x, y)) or 0)


def find_child(hwnd: int, class_name: str) -> int:
    return int(api().FindWindowExW(hwnd, None, class_name, None) or 0)


def has_child_windows(hwnd: int) -> bool:
    return bool(api().FindWindowExW(hwnd, None, None, None))


# --- Monitores --------------------------------------------------------------


@dataclass(frozen=True)
class MonitorRaw:
    handle: int
    device: str
    primary: bool
    rect: Rect
    work: Rect
    dpi: int


def enum_monitors() -> list[MonitorRaw]:
    a = api()
    handles: list[int] = []

    def _cb(hmon, _hdc, _rect, _lparam):
        if hmon:
            handles.append(int(hmon))
        return True

    proc = a.MONITORENUMPROC(_cb)
    a.EnumDisplayMonitors(None, None, proc, 0)
    out: list[MonitorRaw] = []
    for handle in handles:
        info = MONITORINFOEXW()
        info.cbSize = ctypes.sizeof(MONITORINFOEXW)
        if not a.GetMonitorInfoW(handle, ctypes.byref(info)):
            continue
        dpi_x, dpi_y = UINT(96), UINT(96)
        if a.GetDpiForMonitor(handle, MDT_EFFECTIVE_DPI, ctypes.byref(dpi_x), ctypes.byref(dpi_y)) != 0:
            dpi_x.value = 96
        out.append(MonitorRaw(handle, info.szDevice, bool(info.dwFlags & MONITORINFOF_PRIMARY),
                              info.rcMonitor.to_rect(), info.rcWork.to_rect(), int(dpi_x.value)))
    return out


def monitor_from_window(hwnd: int) -> int:
    return int(api().MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST) or 0)


def monitor_from_rect(rect: Rect) -> int:
    r = RECT(rect.left, rect.top, rect.right, rect.bottom)
    return int(api().MonitorFromRect(ctypes.byref(r), MONITOR_DEFAULTTONEAREST) or 0)


def virtual_screen() -> Rect:
    a = api()
    left = a.GetSystemMetrics(SM_XVIRTUALSCREEN)
    top = a.GetSystemMetrics(SM_YVIRTUALSCREEN)
    return Rect(left, top, left + a.GetSystemMetrics(SM_CXVIRTUALSCREEN),
                top + a.GetSystemMetrics(SM_CYVIRTUALSCREEN))


# --- Procesos ---------------------------------------------------------------


def process_table() -> dict[int, tuple[int, str]]:
    """pid → (ppid, ejecutable en minúsculas) desde una instantánea Toolhelp32."""
    a = api()
    snap = a.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snap or snap == ctypes.c_void_p(-1).value:
        raise HandsError("internal", "no se pudo leer la lista de procesos")
    table: dict[int, tuple[int, str]] = {}
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        ok = a.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            table[int(entry.th32ProcessID)] = (int(entry.th32ParentProcessID), entry.szExeFile.lower())
            ok = a.Process32NextW(snap, ctypes.byref(entry))
    finally:
        a.CloseHandle(snap)
    return table


def process_image_name(pid: int) -> str | None:
    """Nombre base del ejecutable (QueryFullProcessImageNameW), en minúsculas."""
    a = api()
    handle = a.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None
    try:
        size = DWORD(1024)
        buf = ctypes.create_unicode_buffer(1024)
        if a.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return ntpath.basename(buf.value).lower()
        return None
    finally:
        a.CloseHandle(handle)


def process_creation_time(pid: int) -> int | None:
    a = api()
    handle = a.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None
    try:
        created, exited, kernel, user = FILETIME(), FILETIME(), FILETIME(), FILETIME()
        if not a.GetProcessTimes(handle, ctypes.byref(created), ctypes.byref(exited),
                                 ctypes.byref(kernel), ctypes.byref(user)):
            return None
        return (int(created.hi) << 32) | int(created.lo)
    finally:
        a.CloseHandle(handle)


def process_alive(pid: int) -> bool:
    a = api()
    handle = a.OpenProcess(SYNCHRONIZE, False, pid)
    if not handle:
        return ctypes.get_last_error() == ERROR_ACCESS_DENIED
    try:
        return a.WaitForSingleObject(handle, 0) != WAIT_OBJECT_0
    finally:
        a.CloseHandle(handle)


def terminate_process(pid: int) -> bool:
    """Termina un proceso. Solo para limpiar procesos propios (pruebas)."""
    a = api()
    handle = a.OpenProcess(PROCESS_TERMINATE, False, pid)
    if not handle:
        return False
    try:
        return bool(a.TerminateProcess(handle, 1))
    finally:
        a.CloseHandle(handle)


def wait_process_exit(pid: int, timeout_ms: int) -> bool:
    """True si el proceso ya no existe al vencer el plazo."""
    a = api()
    handle = a.OpenProcess(SYNCHRONIZE, False, pid)
    if not handle:
        return True
    try:
        return a.WaitForSingleObject(handle, max(0, int(timeout_ms))) == WAIT_OBJECT_0
    finally:
        a.CloseHandle(handle)


# --- Entrada inyectada (siempre etiquetada) ---------------------------------


def key_input(vk: int = 0, scan: int = 0, flags: int = 0) -> INPUT:
    item = INPUT()
    item.type = INPUT_KEYBOARD
    item.u.ki = KEYBDINPUT(vk, scan, flags, 0, INJECT_TAG)
    return item


def vk_input(vk: int, *, up: bool, extended: bool = False) -> INPUT:
    scan = int(api().MapVirtualKeyW(vk, 0)) & 0xFF
    flags = (KEYEVENTF_EXTENDEDKEY if extended else 0) | (KEYEVENTF_KEYUP if up else 0)
    return key_input(vk, scan, flags)


def unicode_inputs(char: str) -> list[INPUT]:
    """Un carácter como unidades UTF-16 (pares sustitutos fuera del BMP)."""
    data = char.encode("utf-16-le")
    units = struct.unpack(f"<{len(data) // 2}H", data)
    out: list[INPUT] = []
    for unit in units:
        out.append(key_input(0, unit, KEYEVENTF_UNICODE))
        out.append(key_input(0, unit, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP))
    return out


def chord_inputs(chord: Chord) -> list[INPUT]:
    return [vk_input(vk, up=up, extended=ext) for vk, up, ext in chord_sequence(chord)]


def mouse_move_input(x: int, y: int, virtual: Rect) -> INPUT:
    nx, ny = normalize_absolute(x, y, virtual)
    item = INPUT()
    item.type = INPUT_MOUSE
    item.u.mi = MOUSEINPUT(nx, ny, 0, MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK,
                           0, INJECT_TAG)
    return item


def mouse_button_inputs(button: str, *, double: bool = False) -> list[INPUT]:
    """Pulsaciones del botón lógico pedido (respeta botones intercambiados)."""
    swapped = bool(api().GetSystemMetrics(SM_SWAPBUTTON))
    physical_left = (button == "left") != swapped
    down, up = ((MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP) if physical_left
                else (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP))
    out: list[INPUT] = []
    for _ in range(2 if double else 1):
        for flag in (down, up):
            item = INPUT()
            item.type = INPUT_MOUSE
            item.u.mi = MOUSEINPUT(0, 0, 0, flag, 0, INJECT_TAG)
            out.append(item)
    return out


def send_inputs(inputs: Sequence[INPUT]) -> int:
    if not inputs:
        return 0
    array = (INPUT * len(inputs))(*inputs)
    return int(api().SendInput(len(inputs), array, ctypes.sizeof(INPUT)))


def cursor_pos() -> tuple[int, int]:
    point = POINT()
    if not api().GetCursorPos(ctypes.byref(point)):
        raise HandsError("internal", "no se pudo leer el cursor")
    return int(point.x), int(point.y)


def modifiers_held() -> bool:
    """¿el usuario mantiene pulsado Ctrl, Alt, Mayús o Win ahora mismo?"""
    a = api()
    return any(a.GetAsyncKeyState(vk) & 0x8000 for vk in (VK_CONTROL, VK_MENU, VK_SHIFT, VK_LWIN, VK_RWIN))


def alt_double_tap() -> None:
    """Dos toques de Alt etiquetados: desbloquean SetForegroundWindow sin dejar
    activado el menú de la ventana que estaba al frente (método de AutoHotkey)."""
    send_inputs([vk_input(VK_MENU, up=False), vk_input(VK_MENU, up=True),
                 vk_input(VK_MENU, up=False), vk_input(VK_MENU, up=True)])


def wait_until(predicate: Callable[[], bool], timeout_s: float, interval_s: float = 0.02) -> bool:
    deadline = time.monotonic() + timeout_s
    while True:
        if predicate():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(interval_s)
