"""Guardián del anfitrión: atajo global de parada, vigilancia de la entrada de
el usuario y cambios de pantalla.

Vive en un hilo propio con su bucle de mensajes:
- `RegisterHotKey(NULL, …)` del acorde de parada: al llegar `WM_HOTKEY` activa
  en el acto el interruptor de parada del anfitrión y encola `hotkey`.
- Ganchos `WH_KEYBOARD_LL` y `WH_MOUSE_LL` (si se pide): la devolución de
  llamada vuelve rápido, siempre encadena `CallNextHookEx`, no hace E/S ni toma
  candados que el trabajador pueda tener. Ignora la entrada con
  `dwExtraInfo == INJECT_TAG` (la del propio anfitrión) y cuenta como
  intervención las pulsaciones, botones, rueda y movimientos que acumulan más
  de 12 px desde el último armado.
- Una ventana oculta (nunca se muestra) de nivel superior con
  `WS_EX_TOOLWINDOW` recibe `WM_DISPLAYCHANGE`.

Los eventos se encolan en una `SimpleQueue`; otro hilo los escribe.

Falla cerrado: si el hilo muere sin que nadie lo detenga, o si los ganchos
dejan de ver la entrada etiquetada del propio anfitrión (Windows quita en
silencio los ganchos que tardan), `failed` queda activo hasta el siguiente
`start`/`stop` y el anfitrión niega toda entrada inyectada.
"""

from __future__ import annotations

import ctypes
import math
import os
import queue
import threading
import time

from asuna.hands.models import HandsError
from asuna.hands.windows import win32
from asuna.hands.windows.protocol import INJECT_TAG

HOTKEY_ID = 0x5348  # «SH»
WH_KEYBOARD_LL, WH_MOUSE_LL = 13, 14
WM_KEYDOWN, WM_SYSKEYDOWN = 0x0100, 0x0104
WM_MOUSEMOVE = 0x0200
LLKHF_INJECTED = 0x10
LLMHF_INJECTED = 0x01
WS_POPUP = 0x80000000
MOVE_THRESHOLD_PX = 12.0
EVENT_INTERVAL_S = 0.5


class _Run:
    """Identidad de UNA ejecución del hilo: una detención pedida para una
    ejecución vieja no se confunde con la de la nueva."""

    __slots__ = ("requested_stop",)

    def __init__(self) -> None:
        self.requested_stop = False


class Guard:
    """Atajo de parada + vigilancia de entrada + cambios de pantalla."""

    def __init__(self, stop_flag: threading.Event, events: "queue.SimpleQueue") -> None:
        self._stop_flag = stop_flag
        self._events = events
        self._thread: threading.Thread | None = None
        self._thread_id = 0
        self._run_token: _Run | None = None
        self._ready = threading.Event()
        self._result: dict[str, bool] = {}
        self._lock = threading.Lock()  # solo entre start/stop (nunca en ganchos)
        self.hotkey: win32.Chord | None = None
        self.watching = False
        # El guardián pedido dejó de funcionar (hilo muerto o ganchos ciegos).
        self.failed = False
        # Estado leído por el trabajador; escrito por los ganchos (asignaciones atómicas).
        self.input_since_arm = False
        self.last_input_kind: str | None = None
        self.tagged_seen = 0
        self.tagged_keyboard = 0
        self.tagged_mouse = 0
        self._accum = 0.0
        self._last_pt: tuple[int, int] | None = None
        self._last_emit: dict[tuple[str, bool], float] = {}

    # --- API del anfitrión (hilo trabajador) ---------------------------------

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self, *, watch_input: bool, hotkey: win32.Chord | None, timeout_s: float = 3.0) -> bool:
        """Arranca (o reinicia) el hilo. Devuelve si el atajo quedó registrado.
        Si se pidió vigilar la entrada y los ganchos no se instalan, falla
        cerrado con `unsupported`."""
        with self._lock:
            self._stop_locked()
            self._ready.clear()
            self._result = {}
            self.failed = False
            self._reset_state()
            token = _Run()
            self._run_token = token
            thread = threading.Thread(target=self._run, args=(watch_input, hotkey, token),
                                      name="shoko-guard", daemon=True)
            self._thread = thread
            thread.start()
            if not self._ready.wait(timeout_s):
                self._stop_locked()
                raise HandsError("internal", "el guardián no respondió")
            result = dict(self._result)
            if watch_input and not result.get("hooks"):
                self._stop_locked()
                self._events.put(("guard_error", {"code": "input_hooks_failed"}))
                raise HandsError("unsupported", "no se pudo vigilar la entrada",
                                 detail={"component": "input_hooks"})
            self.watching = bool(watch_input)
            self.hotkey = hotkey if result.get("hotkey") else None
            return bool(result.get("hotkey"))

    def arm(self) -> None:
        self._reset_state()

    def status(self) -> dict:
        return {"input_since_arm": bool(self.input_since_arm), "last_input_kind": self.last_input_kind,
                "running": self.running, "failed": bool(self.failed)}

    def stop(self) -> None:
        with self._lock:
            self._stop_locked()
            self.failed = False

    def tagged_count(self, kind: str) -> int:
        return self.tagged_keyboard if kind == "keyboard" else self.tagged_mouse

    def mark_blind(self, kind: str) -> None:
        """Los ganchos no vieron la entrada etiquetada del anfitrión: Windows
        los quitó o no se llaman. Se falla cerrado hasta reiniciar."""
        self.failed = True
        self._events.put(("guard_error", {"code": "input_hooks_blind", "kind": kind}))

    def fault(self) -> str | None:
        """Motivo cerrado por el que el guardián pedido no protege, o None."""
        if self.failed:
            return "guard_down"
        if self.watching and not self.running:
            return "guard_down"
        return None

    # --- Internos -----------------------------------------------------------

    def _reset_state(self) -> None:
        self._accum = 0.0
        self._last_emit = {}  # la primera intervención tras armar se informa al momento
        try:
            self._last_pt = win32.cursor_pos()
        except Exception:
            self._last_pt = None
        self.last_input_kind = None
        self.input_since_arm = False

    def _stop_locked(self, timeout_s: float = 2.0) -> None:
        thread = self._thread
        if thread is None:
            return
        if self._run_token is not None:
            self._run_token.requested_stop = True
        if self._thread_id:
            try:
                win32.api().PostThreadMessageW(self._thread_id, win32.WM_QUIT, 0, 0)
            except Exception:
                pass
        thread.join(timeout_s)
        self._thread = None
        self._thread_id = 0
        self.hotkey = None
        self.watching = False

    def _user_input(self, kind: str, injected: bool) -> None:
        self.input_since_arm = True
        self.last_input_kind = kind
        # Una emisión cada 500 ms por (tipo, inyectada): el movimiento físico de
        # el usuario no tapa la señal de que OTRO programa está inyectando entrada.
        key = (kind, injected)
        now = time.monotonic()
        if now - self._last_emit.get(key, 0.0) >= EVENT_INTERVAL_S:
            self._last_emit[key] = now
            self._events.put(("user_input", {"kind": kind, "injected": injected}))

    def _keyboard_hook(self, code, wparam, lparam):
        try:
            if code >= 0 and lparam:
                info = win32.KBDLLHOOKSTRUCT.from_address(lparam)
                if info.dwExtraInfo == INJECT_TAG:
                    self.tagged_seen += 1
                    self.tagged_keyboard += 1
                elif wparam in (WM_KEYDOWN, WM_SYSKEYDOWN):
                    self._user_input("keyboard", bool(info.flags & LLKHF_INJECTED))
        except Exception:
            pass
        return win32.api().CallNextHookEx(None, code, wparam, lparam)

    def _mouse_hook(self, code, wparam, lparam):
        try:
            if code >= 0 and lparam:
                info = win32.MSLLHOOKSTRUCT.from_address(lparam)
                point = (int(info.pt.x), int(info.pt.y))
                if info.dwExtraInfo == INJECT_TAG:
                    self.tagged_seen += 1
                    self.tagged_mouse += 1
                    self._last_pt = point
                elif wparam == WM_MOUSEMOVE:
                    last = self._last_pt
                    self._last_pt = point
                    if last is not None:
                        self._accum += math.hypot(point[0] - last[0], point[1] - last[1])
                    if self._accum > MOVE_THRESHOLD_PX:
                        self._user_input("mouse", bool(info.flags & LLMHF_INJECTED))
                else:
                    self._user_input("mouse", bool(info.flags & LLMHF_INJECTED))
        except Exception:
            pass
        return win32.api().CallNextHookEx(None, code, wparam, lparam)

    def _wndproc(self, hwnd, msg, wparam, lparam):
        try:
            if msg == win32.WM_DISPLAYCHANGE:
                self._events.put(("display_changed", {}))
        except Exception:
            pass
        return win32.api().DefWindowProcW(hwnd, msg, wparam, lparam)

    def _run(self, watch_input: bool, hotkey: win32.Chord | None, token: _Run) -> None:
        a = win32.api()
        msg = win32.MSG()
        a.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)  # crea la cola del hilo
        self._thread_id = int(a.GetCurrentThreadId())
        hmod = a.GetModuleHandleW(None)
        class_name = f"ShokoHandsGuard{os.getpid()}"
        registered = False
        kb_hook = ms_hook = None
        hwnd = None
        class_atom = 0
        # Las funciones ctypes viven en variables locales mientras el hilo corre.
        wndproc = a.WNDPROC(self._wndproc)
        kb_proc = a.HOOKPROC(self._keyboard_hook)
        ms_proc = a.HOOKPROC(self._mouse_hook)
        looped = False
        result = {"hotkey": False, "hooks": False, "window": False}
        try:
            try:
                if hotkey is not None:
                    registered = bool(a.RegisterHotKey(None, HOTKEY_ID,
                                                       hotkey.hotkey_mods | win32.MOD_NOREPEAT, hotkey.vk))
                if watch_input:
                    kb_hook = a.SetWindowsHookExW(WH_KEYBOARD_LL, kb_proc, hmod, 0)
                    ms_hook = a.SetWindowsHookExW(WH_MOUSE_LL, ms_proc, hmod, 0)
                wc = win32.WNDCLASSEXW()
                wc.cbSize = ctypes.sizeof(win32.WNDCLASSEXW)
                wc.lpfnWndProc = ctypes.cast(wndproc, ctypes.c_void_p).value
                wc.hInstance = hmod
                wc.lpszClassName = class_name
                class_atom = a.RegisterClassExW(ctypes.byref(wc))
                if class_atom:
                    hwnd = a.CreateWindowExW(win32.WS_EX_TOOLWINDOW, class_name, "", WS_POPUP,
                                             0, 0, 0, 0, None, None, hmod, None)
                result = {"hotkey": registered, "hooks": bool(kb_hook and ms_hook), "window": bool(hwnd)}
            finally:
                self._result = result
                self._ready.set()
            if not (watch_input and not result["hooks"]):
                looped = True
                while True:
                    got = a.GetMessageW(ctypes.byref(msg), None, 0, 0)
                    if got == 0 or got == -1:
                        break
                    if msg.message == win32.WM_HOTKEY and not msg.hwnd and msg.wParam == HOTKEY_ID:
                        self._stop_flag.set()
                        self._events.put(("hotkey", {"name": "stop"}))
                        continue
                    a.TranslateMessage(ctypes.byref(msg))
                    a.DispatchMessageW(ctypes.byref(msg))
        except Exception:
            self._events.put(("guard_error", {"code": "guard_failed"}))
        finally:
            if kb_hook:
                a.UnhookWindowsHookEx(kb_hook)
            if ms_hook:
                a.UnhookWindowsHookEx(ms_hook)
            if registered:
                a.UnregisterHotKey(None, HOTKEY_ID)
            if hwnd:
                a.DestroyWindow(hwnd)
            if class_atom:
                a.UnregisterClassW(class_name, hmod)
            if looped and not token.requested_stop:
                # Nadie lo detuvo: sin ganchos ni atajo, el anfitrión debe
                # fallar cerrado en vez de creer que el usuario no intervino.
                if token is self._run_token:
                    self.failed = True
                self._events.put(("guard_error", {"code": "guard_exited"}))
