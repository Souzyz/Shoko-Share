"""Proceso anfitrión de Manos en Windows (UI Automation + Win32).

Uso: ``python -X utf8 -u -m asuna.hands.windows.host --parent-pid N``.

Hilos:
- principal: lee stdin línea a línea; atiende `stop`, `reset_stop`, `cancel`
  y `shutdown` al instante (sin cola) y encola el resto;
- trabajador: UNO, con COM en MTA, dueño de `IUIAutomation`; ejecuta las
  operaciones de una en una;
- emisor: escribe los eventos del guardián;
- vigía del padre: `OpenProcess(SYNCHRONIZE)` + `WaitForSingleObject`; si el
  proceso de Shoko muere, el anfitrión sale.

Toda línea de salida se escribe bajo un candado y se vacía al momento. Nada
de lo que se escribe en stderr contiene títulos, textos ni rutas.
"""

from __future__ import annotations

import argparse
import base64
import json
import ntpath
import os
import queue
import re
import subprocess
import sys
import threading
import time
from collections import OrderedDict

from asuna.hands.models import ERROR_CODES, HandsError, Rect
from asuna.hands.windows import protocol as P
from asuna.hands.windows import win32
from asuna.hands.windows.capture import CaptureRegistry, capture_rect, capture_window
from asuna.hands.windows.guard import Guard

MAX_TEXT = 20_000
MAX_READ = 200_000
MAX_LIST = 64
IMMEDIATE_OPS = P.IMMEDIATE_OPS
QUEUED_OPS = P.ALL_OPS - IMMEDIATE_OPS
CREATE_NEW_CONSOLE = 0x00000010
# Tras un carácter o acorde que puede mover el foco (Tab, Intro…), margen para
# que la app lo procese antes de volver a comprobar el elemento con el foco.
FOCUS_SETTLE_S = 0.06
# Plazo para que el guardián vea la primera entrada etiquetada del anfitrión.
CANARY_TIMEOUT_S = 1.0
MAX_CANCELLED = 256
FOCUS_MOVING_CHARS = frozenset({"\t", "\n"})
_ID_RE = re.compile(rb'"id"\s*:\s*(\d{1,15})')
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


# --- Validación de argumentos --------------------------------------------------


def _bad(what: str) -> HandsError:
    return HandsError("invalid_args", f"argumento inválido: {what}")


def arg_int(args: dict, key: str, *, default: object = ..., lo: int | None = None,
            hi: int | None = None, nullable: bool = False) -> int | None:
    value = args.get(key, default)
    if value is ... :
        raise _bad(key)
    if value is None and nullable:
        return None
    if not isinstance(value, int) or isinstance(value, bool):
        raise _bad(key)
    if (lo is not None and value < lo) or (hi is not None and value > hi):
        raise _bad(key)
    return value


def arg_bool(args: dict, key: str, default: bool) -> bool:
    value = args.get(key, default)
    if not isinstance(value, bool):
        raise _bad(key)
    return value


def arg_str(args: dict, key: str, *, default: object = ..., max_len: int = 4096,
            nullable: bool = False, min_len: int = 0) -> str | None:
    value = args.get(key, default)
    if value is ...:
        raise _bad(key)
    if value is None and nullable:
        return None
    if not isinstance(value, str) or len(value) > max_len or len(value) < min_len or "\x00" in value:
        raise _bad(key)
    return value


def arg_list(args: dict, key: str, kind: type, *, max_items: int = MAX_LIST, max_len: int = 4096) -> list:
    value = args.get(key, [])
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > max_items:
        raise _bad(key)
    for item in value:
        if kind is int:
            if not isinstance(item, int) or isinstance(item, bool) or item < 0:
                raise _bad(key)
        elif not isinstance(item, str) or len(item) > max_len or "\x00" in item:
            raise _bad(key)
    return list(value)


def arg_rect(args: dict, key: str) -> Rect | None:
    value = args.get(key)
    if value is None:
        return None
    if (not isinstance(value, list) or len(value) != 4
            or any(not isinstance(v, int) or isinstance(v, bool) for v in value)):
        raise _bad(key)
    rect = Rect.from_list(value)
    if not (0 < rect.width <= 32768 and 0 < rect.height <= 32768):
        raise _bad(key)
    return rect


def check_known(args: dict, allowed: set[str]) -> None:
    unknown = set(args) - allowed
    if unknown:
        raise HandsError("invalid_args", "argumentos desconocidos", detail={"unknown": sorted(unknown)[:8]})


def normalize_typed_text(text: str) -> list[str]:
    """Saltos de línea a «\\n»; rechaza otros caracteres de control."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if _CONTROL_CHARS.search(text):
        raise HandsError("invalid_args", "el texto contiene caracteres de control")
    return list(text)


# --- Monitores ----------------------------------------------------------------------


class Monitors:
    def __init__(self) -> None:
        ordered = win32.order_monitors(win32.enum_monitors())
        self.items: list[tuple[int, win32.MonitorRaw]] = [(i + 1, m) for i, m in enumerate(ordered)]

    def index_of(self, handle: int) -> int:
        for index, mon in self.items:
            if mon.handle == handle:
                return index
        return 0

    def by_index(self, index: int) -> win32.MonitorRaw | None:
        for idx, mon in self.items:
            if idx == index:
                return mon
        return None

    def by_handle(self, handle: int) -> win32.MonitorRaw | None:
        for _idx, mon in self.items:
            if mon.handle == handle:
                return mon
        return None

    def to_list(self) -> list[dict]:
        return [{"index": index, "device": mon.device, "primary": mon.primary, "rect": mon.rect.to_list(),
                 "work": mon.work.to_list(), "dpi": mon.dpi, "scale": round(mon.dpi / 96.0, 4)}
                for index, mon in self.items]


# --- Anfitrión ----------------------------------------------------------------------


class Host:
    def __init__(self, parent_pid: int, out_stream) -> None:
        self.pid = os.getpid()
        self.parent_pid = parent_pid
        self.dpi_awareness = "unknown"
        self._out = out_stream
        self._write_lock = threading.Lock()
        self.stop_flag = threading.Event()
        self._queue: queue.Queue = queue.Queue()
        self._events: queue.SimpleQueue = queue.SimpleQueue()
        self._extra_protected: frozenset[int] = frozenset()
        self._launched: dict[int, subprocess.Popen] = {}
        self._captures = CaptureRegistry()
        self.guard = Guard(self.stop_flag, self._events)
        self._stop_chord: win32.Chord | None = None
        self._uia = None
        self._closing = False
        self._close_lock = threading.Lock()
        self._worker: threading.Thread | None = None
        self._emitter: threading.Thread | None = None
        # Cancelación por id: una petición cancelada que aún no empezó no se
        # ejecuta nunca; la que está en curso ve `_cancel` y se interrumpe.
        self._exec_lock = threading.Lock()
        self._current_rid: int | None = None
        self._cancel = threading.Event()
        self._cancelled: OrderedDict[int, None] = OrderedDict()
        self._handlers = {op: getattr(self, "op_" + op) for op in QUEUED_OPS}

    # --- E/S ---------------------------------------------------------------------

    def write(self, obj: dict) -> None:
        data = json.dumps(obj, ensure_ascii=True, separators=(",", ":")).encode("ascii") + b"\n"
        with self._write_lock:
            try:
                self._out.write(data)
                self._out.flush()
            except (OSError, ValueError):
                pass

    def respond_ok(self, rid: int, result: dict) -> None:
        self.write({"id": rid, "ok": True, "result": result})

    def respond_error(self, rid: int, code: str, message: str, attempted: bool = False,
                      detail: dict | None = None) -> None:
        if code not in ERROR_CODES:
            code = "internal"
        self.write({"id": rid, "ok": False, "error": {"code": code, "message": message,
                                                     "attempted": bool(attempted), "detail": detail or {}}})

    def handle_line(self, line: bytes) -> None:
        rid: int | None = None
        try:
            msg = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            match = _ID_RE.search(line)
            if match:
                self.respond_error(int(match.group(1)), "invalid_args", "línea mal formada")
            return
        if not isinstance(msg, dict):
            return
        raw_id = msg.get("id")
        if isinstance(raw_id, int) and not isinstance(raw_id, bool) and raw_id >= 0:
            rid = raw_id
        if rid is None:
            return
        op = msg.get("op")
        args = msg.get("args", {})
        if args is None:
            args = {}
        if not isinstance(op, str) or op not in P.ALL_OPS or not isinstance(args, dict):
            self.respond_error(rid, "invalid_args", "operación desconocida o argumentos inválidos")
            return
        if op == "stop":
            self.stop_flag.set()
            self.respond_ok(rid, {})
        elif op == "reset_stop":
            self.stop_flag.clear()
            self.respond_ok(rid, {})
        elif op == "cancel":
            target = args.get("id")
            if not isinstance(target, int) or isinstance(target, bool) or target < 0:
                self.respond_error(rid, "invalid_args", "argumento inválido: id")
                return
            self.cancel_request(target)
            self.respond_ok(rid, {})
        elif op == "shutdown":
            self.respond_ok(rid, {})
            self.shutdown("request")
        elif self._closing:
            self.respond_error(rid, "host_unavailable", "el anfitrión se está cerrando")
        else:
            self._queue.put((rid, op, args))

    # --- ciclo de vida ---------------------------------------------------------------

    def run(self, stdin) -> None:
        self._worker = threading.Thread(target=self._work, name="shoko-host-worker", daemon=True)
        self._emitter = threading.Thread(target=self._emit_loop, name="shoko-host-events", daemon=True)
        self._worker.start()
        self._emitter.start()
        if self.parent_pid > 0:
            threading.Thread(target=self._watch_parent, name="shoko-host-parent", daemon=True).start()
        while True:
            try:
                line = stdin.readline()
            except (OSError, ValueError):
                break
            if not line:
                break
            if line.strip():
                self.handle_line(line)
        self.shutdown("eof")

    def shutdown(self, _reason: str) -> None:
        with self._close_lock:
            if self._closing:
                return
            self._closing = True
        self.stop_flag.set()
        try:
            self.guard.stop()
        except Exception:
            pass
        self._queue.put(None)
        if self._worker is not None and self._worker is not threading.current_thread():
            self._worker.join(3.0)
        self._events.put(None)
        if self._emitter is not None and self._emitter is not threading.current_thread():
            self._emitter.join(1.0)
        with self._write_lock:
            try:
                self._out.flush()
            except (OSError, ValueError):
                pass
        os._exit(0)

    def _watch_parent(self) -> None:
        a = win32.api()
        handle = a.OpenProcess(win32.SYNCHRONIZE, False, self.parent_pid)
        if handle:
            try:
                a.WaitForSingleObject(handle, win32.INFINITE)
            finally:
                a.CloseHandle(handle)
        self.shutdown("parent_gone")

    def _emit_loop(self) -> None:
        while True:
            item = self._events.get()
            if item is None:
                return
            name, data = item
            self.write({"event": name, "data": data})

    def _work(self) -> None:
        from asuna.hands.windows import uia as uia_mod

        com_ok = True
        try:
            uia_mod.com_init_mta()
        except HandsError:
            com_ok = False
        try:
            while True:
                item = self._queue.get()
                if item is None:
                    return
                rid, op, args = item
                if not self._begin(rid):
                    self.respond_error(rid, "stopped", "petición cancelada antes de empezar")
                    continue
                try:
                    self._execute(rid, op, args, com_ok)
                finally:
                    self._end()
        finally:
            if self._uia is not None:
                try:
                    self._uia.close()
                except Exception:
                    pass
                self._uia = None
            if com_ok:
                uia_mod.com_uninit()

    # --- cancelación por id -----------------------------------------------------------

    def cancel_request(self, rid: int) -> None:
        """Hilo lector: interrumpe la petición `rid` si está en curso; si aún
        no empezó, queda marcada y el trabajador la descarta sin ejecutarla."""
        with self._exec_lock:
            if self._current_rid == rid:
                self._cancel.set()
                return
            self._cancelled[rid] = None
            while len(self._cancelled) > MAX_CANCELLED:
                self._cancelled.popitem(last=False)

    def _begin(self, rid: int) -> bool:
        with self._exec_lock:
            if rid in self._cancelled:
                del self._cancelled[rid]
                return False
            self._current_rid = rid
            self._cancel.clear()
            return True

    def _end(self) -> None:
        with self._exec_lock:
            self._current_rid = None
            self._cancel.clear()

    def check_cancel(self, attempted: bool = False, detail: dict | None = None) -> None:
        if self._cancel.is_set():
            raise HandsError("stopped", "petición cancelada", attempted=attempted, detail=detail)

    def _execute(self, rid: int, op: str, args: dict, com_ok: bool = True) -> None:
        try:
            if self._closing:
                raise HandsError("host_unavailable", "el anfitrión se está cerrando")
            if not com_ok and op in {"snapshot", "element", "set_value", "invoke", "toggle", "select",
                                     "expand", "read_text"}:
                raise HandsError("unsupported", "UI Automation no está disponible")
            result = self._handlers[op](args)
            self.respond_ok(rid, result)
        except HandsError as exc:
            self.respond_error(rid, exc.code, str(exc), exc.attempted, _safe_detail(exc.detail))
        except Exception as exc:  # noqa: BLE001 - frontera del proceso
            try:
                sys.stderr.write(f"shoko-host: fallo interno en {op}: {type(exc).__name__}\n")
                sys.stderr.flush()
            except Exception:
                pass
            self.respond_error(rid, "internal", "error interno del anfitrión", op in P.MUTATING_OPS,
                               {"type": type(exc).__name__})

    # --- utilidades ----------------------------------------------------------------------

    def uia(self):
        if self._uia is None:
            from asuna.hands.windows.uia import Uia

            self._uia = Uia()
        return self._uia

    def protected_pids(self, table: dict | None = None) -> set[int]:
        """Pids sobre los que Manos nunca actúa.

        - el pid padre (el proceso de la ventana principal de Shoko) SIN sus
          descendientes: sus hijos (el navegador CDP de Shoko, servidores que
          lanzó una tarea) son objetivos legítimos de una tarea;
        - el propio anfitrión (sus hijos son las apps que lanzó la tarea);
        - los pids de `protect` (p. ej. el Player del avatar) CON todos sus
          descendientes, salvo la rama del anfitrión."""
        if table is None:
            table = win32.process_table()
        parents = {pid: ppid for pid, (ppid, _exe) in table.items()}
        explicit = set(self._extra_protected) - {0}
        out = explicit | {self.pid}
        if self.parent_pid > 0:
            out.add(self.parent_pid)
        out |= win32.descendants(explicit, parents, stop_at={self.pid})
        return out

    def _process_name(self, pid: int, table: dict, cache: dict[int, str]) -> str:
        name = cache.get(pid)
        if name is None:
            name = win32.process_image_name(pid) or (table.get(pid, (0, ""))[1]) or ""
            cache[pid] = name
        return name

    @staticmethod
    def app_window(hwnd: int, class_name: str | None = None) -> tuple[int, int]:
        """(CoreWindow, pid efectivo) de un marco compartido de la Tienda cuyo
        contenido pinta OTRO proceso; (0, 0) en cualquier otro caso."""
        core = win32.hosted_app_window(hwnd, class_name)
        if not core:
            return 0, 0
        core_pid = win32.window_pid(core)
        if not core_pid or core_pid == win32.window_pid(hwnd):
            return 0, 0
        return core, core_pid

    def window_dict(self, hwnd: int, monitors: Monitors, protected: set[int], table: dict,
                    names: dict[int, str], fg_root: int) -> dict:
        pid = win32.window_pid(hwnd)
        class_name = win32.window_class(hwnd)
        _core, app_pid = self.app_window(hwnd, class_name)
        rect = win32.frame_rect(hwnd) or Rect(0, 0, 0, 0)
        return {
            "hwnd": hwnd, "pid": pid, "process": self._process_name(pid, table, names),
            "title": win32.window_title(hwnd), "class_name": class_name,
            "rect": rect.to_list(), "monitor": monitors.index_of(win32.monitor_from_window(hwnd)),
            "visible": win32.is_visible(hwnd), "minimized": win32.is_minimized(hwnd),
            "maximized": win32.is_maximized(hwnd), "foreground": fg_root == hwnd,
            "protected": pid in protected or (bool(app_pid) and app_pid in protected),
            "app_pid": app_pid,
            "app_process": self._process_name(app_pid, table, names) if app_pid else "",
        }

    def fresh_window(self, hwnd: int) -> dict:
        table = win32.process_table()
        return self.window_dict(hwnd, Monitors(), self.protected_pids(table), table, {}, win32.foreground_root())

    def is_protected_window(self, hwnd: int, pid: int, protected: set[int] | None = None) -> bool:
        """La ventana es de Shoko por su pid o por el de la app que aloja."""
        if protected is None:
            protected = self.protected_pids()
        if pid in protected:
            return True
        _core, app_pid = self.app_window(hwnd)
        return bool(app_pid) and app_pid in protected

    def validate_window(self, hwnd: int, expect_pid: int) -> None:
        if not win32.is_window(hwnd):
            raise HandsError("target_gone", "la ventana ya no existe")
        pid = win32.window_pid(hwnd)
        if pid != expect_pid:
            raise HandsError("target_changed", "la ventana ya no pertenece al proceso esperado")
        if self.is_protected_window(hwnd, pid):
            raise HandsError("protected_target", "Manos no actúa sobre ventanas de Shoko")
        if win32.ancestor(hwnd, win32.GA_ROOT) != hwnd:
            raise HandsError("invalid_args", "no es una ventana de nivel superior")

    def check_stop(self, attempted: bool = False, detail: dict | None = None) -> None:
        if self.stop_flag.is_set():
            raise HandsError("stopped", "detenido por el usuario", attempted=attempted, detail=detail)

    def check_user(self, attempted: bool = False, detail: dict | None = None) -> None:
        # Un guardián pedido que murió o quedó ciego no puede decir que el usuario no
        # intervino: se falla cerrado en vez de dar la entrada por buena.
        fault = self.guard.fault()
        if fault is not None:
            raise HandsError("unsupported", "el guardián de Shoko no está vigilando", attempted=attempted,
                             detail={**(detail or {}), "reason": fault})
        if self.guard.watching and self.guard.input_since_arm:
            raise HandsError("user_input", "el usuario usó el teclado o el ratón", attempted=attempted,
                             detail=detail)

    @staticmethod
    def bound_window(args: dict) -> tuple[int | None, int | None]:
        """`hwnd`/`expect_pid` opcionales de las operaciones por ref: los dos o ninguno."""
        hwnd = arg_int(args, "hwnd", default=None, lo=1, nullable=True)
        expect_pid = arg_int(args, "expect_pid", default=None, lo=1, nullable=True)
        if (hwnd is None) != (expect_pid is None):
            raise HandsError("invalid_args", "hwnd y expect_pid van juntos")
        return hwnd, expect_pid

    def resolve(self, ref: object, *, hwnd: int | None = None, expect_pid: int | None = None):
        """Ref → entrada revalidada. Con `hwnd`, la ref debe salir de una
        instantánea de ESA ventana (y de `expect_pid`); si no, `target_changed`
        sin intentar nada: un elemento visto en otra ventana no hereda la
        aprobación de esta. Una app colgada se rechaza antes de hablarle por
        UI Automation (la llamada bloquearía al trabajador hasta el plazo)."""
        uia = self.uia()
        entry = uia.refs.get(ref)
        if entry is None:
            raise HandsError("target_gone", "la ref ya no es válida")
        if hwnd is not None:
            if entry.hwnd != hwnd or entry.pid != expect_pid:
                raise HandsError("target_changed", "la ref es de otra ventana",
                                 detail={"reason": "ref_window"})
            self.validate_window(hwnd, int(expect_pid or 0))
        else:
            if not win32.is_window(entry.hwnd):
                raise HandsError("target_gone", "la ventana del elemento ya no existe")
            if win32.window_pid(entry.hwnd) != entry.pid:
                raise HandsError("target_changed", "la ventana del elemento cambió de proceso")
            if self.is_protected_window(entry.hwnd, entry.pid):
                raise HandsError("protected_target", "Manos no actúa sobre ventanas de Shoko")
        self._require_responsive(entry.hwnd)
        uia.revalidate(entry)
        return entry

    def bring_to_front(self, hwnd: int, *, attempted: bool) -> None:
        """Restaura si está minimizada y la trae al frente con rodeos de menos
        a más invasivos (SetForegroundWindow, AttachThreadInput, minimizar y
        restaurar la propia ventana, doble Alt etiquetado). Cada paso se
        verifica (≈3 s en total como mucho); si ninguno basta, `not_foreground`."""
        a = win32.api()
        if not win32.is_window(hwnd) or not win32.is_visible(hwnd):
            raise HandsError("target_gone", "la ventana ya no está visible")
        if win32.is_minimized(hwnd):
            a.ShowWindow(hwnd, win32.SW_RESTORE)
            win32.wait_until(lambda: not win32.is_minimized(hwnd), 1.0)
        if win32.is_foreground_loose(hwnd):
            return
        a.SetForegroundWindow(hwnd)
        if win32.wait_until(lambda: win32.is_foreground_loose(hwnd), 0.25):
            return
        fg = win32.foreground_window()
        mine = int(a.GetCurrentThreadId())
        fg_tid = win32.window_thread(fg) if fg else 0
        attached = False
        if fg_tid and fg_tid != mine:
            attached = bool(a.AttachThreadInput(mine, fg_tid, True))
        try:
            a.BringWindowToTop(hwnd)
            a.SetForegroundWindow(hwnd)
        finally:
            if attached:
                a.AttachThreadInput(mine, fg_tid, False)
        if win32.wait_until(lambda: win32.is_foreground_loose(hwnd), 0.35):
            return
        # Minimizar y restaurar la PROPIA ventana objetivo (ya validada): Windows
        # activa la ventana que se restaura aunque el primer plano lo retenga
        # una ventana de más integridad (p. ej. la ventana invisible de un
        # servicio), donde AttachThreadInput y el Alt fallan por UIPI
        # (comprobado en esta máquina con GameInputServiceWindow). Va ANTES del
        # Alt porque no inyecta nada en la ventana que el usuario tiene al frente.
        # Conserva el estado: una ventana maximizada vuelve maximizada.
        cycled = False
        a.ShowWindow(hwnd, win32.SW_MINIMIZE)
        win32.wait_until(lambda: win32.is_minimized(hwnd), 0.6)
        if win32.is_minimized(hwnd):
            a.ShowWindow(hwnd, win32.SW_RESTORE)
            cycled = True
            win32.wait_until(lambda: not win32.is_minimized(hwnd), 1.0)
            if win32.wait_until(lambda: win32.is_foreground_loose(hwnd), 0.6):
                return
        alt_sent = False
        if not win32.modifiers_held():  # nunca mezclar Alt con teclas que el usuario mantiene pulsadas
            win32.alt_double_tap()
            alt_sent = True
        a.SetForegroundWindow(hwnd)
        if win32.wait_until(lambda: win32.is_foreground_loose(hwnd), 0.4):
            return
        raise HandsError("not_foreground", "no se pudo traer la ventana al frente", attempted=attempted,
                         detail={"attached": attached, "alt_sent": alt_sent, "cycled": cycled,
                                 "no_foreground": not fg})

    # --- operaciones de lectura --------------------------------------------------------

    def op_hello(self, args: dict) -> dict:
        return {"pid": self.pid, "version": P.PROTOCOL_VERSION, "dpi_awareness": self.dpi_awareness,
                "protected_pids": sorted(self.protected_pids())}

    def op_protect(self, args: dict) -> dict:
        check_known(args, {"pids"})
        pids = arg_list(args, "pids", int)
        self._extra_protected = frozenset(p for p in pids if p > 0)
        return {"protected_pids": sorted(self.protected_pids())}

    def op_monitors(self, args: dict) -> dict:
        return {"monitors": Monitors().to_list()}

    def op_windows(self, args: dict) -> dict:
        check_known(args, {"include_minimized", "include_protected"})
        include_minimized = arg_bool(args, "include_minimized", True)
        include_protected = arg_bool(args, "include_protected", False)
        monitors = Monitors()
        table = win32.process_table()
        protected = self.protected_pids(table)
        names: dict[int, str] = {}
        fg_root = win32.foreground_root()
        skip = win32.shell_windows()
        out = []
        for hwnd in win32.enum_top_windows():
            if hwnd in skip or not win32.is_visible(hwnd) or win32.is_cloaked(hwnd):
                continue
            ex = win32.ex_style(hwnd)
            app_window = bool(ex & win32.WS_EX_APPWINDOW)
            if not app_window and (win32.owner(hwnd) or ex & win32.WS_EX_TOOLWINDOW):
                continue
            if not include_minimized and win32.is_minimized(hwnd):
                continue
            info = self.window_dict(hwnd, monitors, protected, table, names, fg_root)
            if info["protected"] and not include_protected:
                continue
            out.append(info)
        return {"windows": out}

    def op_window_info(self, args: dict) -> dict:
        check_known(args, {"hwnd"})
        hwnd = arg_int(args, "hwnd", lo=1)
        if not win32.is_window(hwnd):
            raise HandsError("target_gone", "la ventana ya no existe")
        return {"window": self.fresh_window(hwnd)}

    def op_wait_window(self, args: dict) -> dict:
        check_known(args, {"pids", "process_names", "class_names", "title_contains", "exclude_hwnds",
                           "timeout_s"})
        pids = [p for p in arg_list(args, "pids", int) if p > 0]
        names = {n.lower() for n in arg_list(args, "process_names", str, max_len=260)}
        classes = {c.lower() for c in arg_list(args, "class_names", str, max_len=256)}
        title = arg_str(args, "title_contains", default=None, max_len=256, nullable=True)
        exclude = set(arg_list(args, "exclude_hwnds", int, max_items=4096))
        timeout = args.get("timeout_s", 10.0)
        if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or not 0 <= timeout <= 120:
            raise _bad("timeout_s")
        if not pids and not names:
            raise HandsError("invalid_args", "hace falta un pid o un nombre de proceso")
        title_cf = title.casefold() if title else None
        deadline = time.monotonic() + float(timeout)
        while True:
            self.check_stop()
            self.check_cancel()
            hwnd = self._find_window(pids, names, classes, title_cf, exclude)
            if hwnd:
                return {"window": self.fresh_window(hwnd)}
            if time.monotonic() >= deadline:
                return {"window": None}
            time.sleep(0.1)

    def _find_window(self, pids: list[int], names: set[str], classes: set[str], title_cf: str | None,
                     exclude: set[int]) -> int:
        table = win32.process_table()
        parents = {pid: ppid for pid, (ppid, _exe) in table.items()}
        protected = self.protected_pids(table)
        family = set(pids) | win32.descendants(pids, parents, created=win32.process_creation_time,
                                               unknown_ok=False)
        cache: dict[int, str] = {}

        def matches(pid: int) -> bool:
            return pid in family or (bool(names) and self._process_name(pid, table, cache) in names)

        for hwnd in win32.enum_top_windows():
            if hwnd in exclude or not win32.is_visible(hwnd) or win32.is_cloaked(hwnd):
                continue
            pid = win32.window_pid(hwnd)
            if pid in protected:
                continue
            class_name = win32.window_class(hwnd)
            # Apps de la Tienda: el marco es de ApplicationFrameHost y el
            # contenido (CoreWindow) del proceso real de la app. Se compara con
            # los dos pids, igual que `windows` informa `app_pid`.
            _core, app_pid = self.app_window(hwnd, class_name)
            if app_pid and app_pid in protected:
                continue
            if not (matches(pid) or (bool(app_pid) and matches(app_pid))):
                continue
            if classes and class_name.lower() not in classes:
                continue
            if title_cf is not None and title_cf not in win32.window_title(hwnd).casefold():
                continue
            return hwnd
        return 0

    def op_snapshot(self, args: dict) -> dict:
        check_known(args, {"hwnd", "expect_pid", "max_nodes", "max_depth"})
        hwnd = arg_int(args, "hwnd", lo=1)
        expect_pid = arg_int(args, "expect_pid", lo=1)
        max_nodes = arg_int(args, "max_nodes", default=400, lo=1, hi=5000)
        max_depth = arg_int(args, "max_depth", default=14, lo=0, hi=60)
        self.validate_window(hwnd, expect_pid)
        self._require_responsive(hwnd)
        # Observar sigue permitido con la parada activa; una parada que llega
        # DURANTE el recorrido lo interrumpe y se informa, nunca se devuelve un
        # árbol recortado como si fuera completo.
        was_stopped = self.stop_flag.is_set()

        def interrupted() -> bool:
            return (not was_stopped and self.stop_flag.is_set()) or self._cancel.is_set()

        result = self.uia().snapshot(hwnd, expect_pid, max_nodes, max_depth, interrupted)
        if interrupted():
            raise HandsError("stopped", "detenido por el usuario durante la observación")
        return result

    def op_element(self, args: dict) -> dict:
        check_known(args, {"ref", "hwnd", "expect_pid"})
        ref = arg_str(args, "ref", max_len=40)
        hwnd, expect_pid = self.bound_window(args)
        entry = self.resolve(ref, hwnd=hwnd, expect_pid=expect_pid)
        return {"element": self.uia().element_dict(ref, entry)}

    def op_read_text(self, args: dict) -> dict:
        check_known(args, {"ref", "max_chars", "hwnd", "expect_pid"})
        ref = arg_str(args, "ref", max_len=40)
        max_chars = arg_int(args, "max_chars", default=20_000, lo=1, hi=MAX_READ)
        hwnd, expect_pid = self.bound_window(args)
        entry = self.resolve(ref, hwnd=hwnd, expect_pid=expect_pid)
        text, truncated, source = self.uia().read_text(entry, max_chars)
        return {"text": text, "truncated": truncated, "source": source}

    def op_capture(self, args: dict) -> dict:
        check_known(args, {"hwnd", "monitor", "max_width"})
        hwnd = arg_int(args, "hwnd", default=None, lo=1, nullable=True)
        monitor = arg_int(args, "monitor", default=None, lo=1, nullable=True)
        max_width = arg_int(args, "max_width", default=1600, lo=32, hi=8192)
        if (hwnd is None) == (monitor is None):
            raise HandsError("invalid_args", "indica una ventana o un monitor")
        if hwnd is not None:
            if not win32.is_window(hwnd):
                raise HandsError("target_gone", "la ventana ya no existe")
            if self.is_protected_window(hwnd, win32.window_pid(hwnd)):
                raise HandsError("protected_target", "Manos no captura ventanas de Shoko")
            rect, png, width, height = capture_window(hwnd, max_width)
            meta = self._captures.add(hwnd, rect)
        else:
            mon = Monitors().by_index(monitor)
            if mon is None:
                raise HandsError("invalid_args", "monitor inexistente")
            png, width, height = capture_rect(mon.rect, max_width)
            rect = mon.rect
            meta = self._captures.add(None, rect)
        return {"capture_id": meta.capture_id, "rect": rect.to_list(), "width": width, "height": height,
                "png_b64": base64.b64encode(png).decode("ascii")}

    # --- guardián ----------------------------------------------------------------------

    def op_guard_start(self, args: dict) -> dict:
        check_known(args, {"watch_input", "hotkey"})
        watch = arg_bool(args, "watch_input", False)
        hotkey_text = arg_str(args, "hotkey", default=None, max_len=64, nullable=True)
        chord = None
        if hotkey_text is not None:
            chord = win32.parse_chord(hotkey_text)
            if not chord.mods or chord.key in win32.MOD_VK:
                raise HandsError("invalid_args", "el atajo de parada necesita modificadores y una tecla")
            self._stop_chord = chord
        registered = self.guard.start(watch_input=watch, hotkey=chord)
        return {"hotkey_registered": registered}

    def op_guard_arm(self, args: dict) -> dict:
        self.guard.arm()
        return {}

    def op_guard_status(self, args: dict) -> dict:
        return self.guard.status()

    def op_guard_stop(self, args: dict) -> dict:
        self.guard.stop()
        return {}

    # --- operaciones mutantes -------------------------------------------------------------

    def op_launch(self, args: dict) -> dict:
        check_known(args, {"path", "args", "cwd"})
        path = arg_str(args, "path", max_len=1024, min_len=3)
        argv = arg_list(args, "args", str)
        cwd = arg_str(args, "cwd", default=None, max_len=1024, nullable=True)
        if not ntpath.isabs(path):
            raise HandsError("invalid_args", "la ruta debe ser absoluta")
        # Solo ejecutables: CreateProcess corre un .bat/.cmd con cmd.exe, que
        # interpretaría los metacaracteres de los argumentos («&», «|»…).
        if ntpath.splitext(path)[1].lower() != ".exe":
            raise HandsError("policy_denied", "Manos solo lanza ejecutables .exe",
                             detail={"reason": "not_executable"})
        if not os.path.isfile(path):
            raise HandsError("not_found", "el ejecutable no existe")
        if cwd is not None and (not ntpath.isabs(cwd) or not os.path.isdir(cwd)):
            raise HandsError("invalid_args", "carpeta de trabajo inválida")
        self.check_stop()
        self._reap()
        try:
            proc = subprocess.Popen([path, *argv], cwd=cwd, close_fds=True, creationflags=CREATE_NEW_CONSOLE)
        except OSError:
            raise HandsError("process_failed", "no se pudo iniciar el programa") from None
        self._launched[proc.pid] = proc
        return {"pid": proc.pid}

    def _reap(self) -> None:
        for pid, proc in list(self._launched.items()):
            if proc.poll() is not None:
                self._launched.pop(pid, None)

    def op_focus(self, args: dict) -> dict:
        check_known(args, {"hwnd", "expect_pid"})
        hwnd = arg_int(args, "hwnd", lo=1)
        expect_pid = arg_int(args, "expect_pid", lo=1)
        self.validate_window(hwnd, expect_pid)
        self._require_responsive(hwnd)  # ShowWindow a una app colgada bloquearía al trabajador
        self.check_stop()
        self.bring_to_front(hwnd, attempted=True)
        return {"window": self.fresh_window(hwnd)}

    def _restore(self, hwnd: int) -> None:
        if win32.is_minimized(hwnd) or win32.is_maximized(hwnd):
            win32.api().ShowWindow(hwnd, win32.SW_RESTORE)
            win32.wait_until(lambda: not win32.is_minimized(hwnd) and not win32.is_maximized(hwnd), 1.5)

    def _set_frame(self, hwnd: int, frame: Rect) -> None:
        window, visible = win32.window_rect(hwnd), win32.frame_rect(hwnd)
        margins = win32.frame_margins(window, visible) if window and visible else (0, 0, 0, 0)
        target = win32.window_rect_for_frame(frame, margins)
        flags = win32.SWP_NOZORDER | win32.SWP_NOACTIVATE | win32.SWP_NOOWNERZORDER
        if not win32.api().SetWindowPos(hwnd, None, target.left, target.top, target.width, target.height, flags):
            raise HandsError("verification_failed", "el sistema no movió la ventana", attempted=True,
                             detail={"reason": "set_window_pos"})

    def _settle(self, hwnd: int, timeout_s: float = 1.0) -> None:
        deadline = time.monotonic() + timeout_s
        last = win32.frame_rect(hwnd)
        stable = 0
        while time.monotonic() < deadline and stable < 2:
            time.sleep(0.06)
            now = win32.frame_rect(hwnd)
            stable = stable + 1 if now == last else 0
            last = now

    def op_place(self, args: dict) -> dict:
        check_known(args, {"hwnd", "expect_pid", "rect", "state", "monitor"})
        hwnd = arg_int(args, "hwnd", lo=1)
        expect_pid = arg_int(args, "expect_pid", lo=1)
        rect = arg_rect(args, "rect")
        state = args.get("state")
        if state not in (None, "normal", "maximized", "minimized"):
            raise _bad("state")
        monitor = arg_int(args, "monitor", default=None, lo=1, nullable=True)
        if rect is None and state is None and monitor is None:
            raise HandsError("invalid_args", "nada que colocar")
        if rect is not None and state in ("maximized",):
            raise HandsError("invalid_args", "un rectángulo no se combina con maximizar")
        self.validate_window(hwnd, expect_pid)
        self._require_responsive(hwnd)  # SetWindowPos/ShowWindow esperan a la app
        monitors = Monitors()
        target = None
        if monitor is not None:
            target = monitors.by_index(monitor)
            if target is None:
                raise HandsError("invalid_args", "monitor inexistente")
        if rect is not None:
            if target is None:
                target = monitors.by_handle(win32.monitor_from_rect(rect))
                if target is None or not any(win32.intersection_area(rect, m.rect) for _i, m in monitors.items):
                    raise HandsError("invalid_args", "el rectángulo queda fuera de los monitores")
            elif not win32.intersection_area(rect, target.rect):
                raise HandsError("invalid_args", "el rectángulo no está en ese monitor")
        self.check_stop()
        a = win32.api()

        if state == "maximized":
            self._restore(hwnd)
            if target is not None:
                current = win32.frame_rect(hwnd) or Rect(0, 0, 800, 600)
                self._set_frame(hwnd, win32.centered_in(current.width, current.height, target.work))
                self._settle(hwnd, 0.6)
            a.ShowWindow(hwnd, win32.SW_MAXIMIZE)
            ok = win32.wait_until(lambda: win32.is_maximized(hwnd) and (
                target is None or win32.monitor_from_window(hwnd) == target.handle), 2.0)
            if not ok:
                raise HandsError("verification_failed", "la ventana no quedó maximizada en ese monitor",
                                 attempted=True)
            return {"window": self.fresh_window(hwnd)}

        request: Rect | None = rect
        if request is not None or target is not None or state == "normal":
            self._restore(hwnd)
        if request is None and target is not None:
            current = win32.frame_rect(hwnd) or Rect(0, 0, 800, 600)
            request = win32.centered_in(current.width, current.height, target.work)
        if request is not None:
            dpi_before = win32.window_dpi(hwnd)
            self._set_frame(hwnd, request)
            self._settle(hwnd)
            frame = win32.frame_rect(hwnd)
            if win32.window_dpi(hwnd) != dpi_before or frame is None or not win32.rect_close(frame, request, 8):
                # Segunda pasada: los bordes y la escala cambian con el DPI.
                self._set_frame(hwnd, request)
                self._settle(hwnd)
            rescaled = win32.window_dpi(hwnd) != dpi_before
            frame = win32.frame_rect(hwnd)
            on_monitor = target is None or win32.monitor_from_window(hwnd) == target.handle
            exact = frame is not None and win32.rect_close(frame, request, 8)
            contained = (frame is not None and target is not None
                         and win32.rect_within(frame, target.work, 8))
            if not on_monitor or not (exact or (rescaled and contained)):
                raise HandsError("verification_failed", "la ventana no quedó donde se pidió", attempted=True,
                                 detail={"expected": request.to_list(),
                                         "actual": frame.to_list() if frame else None,
                                         "rescaled": rescaled})
        if state == "minimized":
            a.ShowWindow(hwnd, win32.SW_MINIMIZE)
            if not win32.wait_until(lambda: win32.is_minimized(hwnd), 1.5):
                raise HandsError("verification_failed", "la ventana no se minimizó", attempted=True)
        elif state == "normal" and (win32.is_minimized(hwnd) or win32.is_maximized(hwnd)):
            raise HandsError("verification_failed", "la ventana no quedó en estado normal", attempted=True)
        return {"window": self.fresh_window(hwnd)}

    def op_close(self, args: dict) -> dict:
        check_known(args, {"hwnd", "expect_pid"})
        hwnd = arg_int(args, "hwnd", lo=1)
        expect_pid = arg_int(args, "expect_pid", lo=1)
        self.validate_window(hwnd, expect_pid)
        # A una app colgada el cierre se le encolaría y ocurriría más tarde, sin
        # que nadie lo observe: se niega antes del efecto.
        self._require_responsive(hwnd)
        self.check_stop()
        if not win32.api().PostMessageW(hwnd, win32.WM_CLOSE, 0, 0):
            raise HandsError("target_gone", "no se pudo pedir el cierre")

        def destroyed() -> bool:
            return not win32.is_window(hwnd) or win32.window_pid(hwnd) != expect_pid

        def gone() -> bool:
            return destroyed() or not win32.is_visible(hwnd)

        if not win32.wait_until(lambda: gone() or self._cancel.is_set(), 5.0, 0.05) or not gone():
            return {"closed": False}  # p. ej. un diálogo de «¿guardar cambios?»
        # Oculta no siempre es destruida todavía: se espera (acotado) a que
        # desaparezca de verdad; una app que solo se esconde (bandeja) cuenta
        # como cerrada a la vista.
        win32.wait_until(destroyed, 1.5, 0.05)
        return {"closed": True}

    def _resolve_for_effect(self, args: dict, extra: frozenset[str] | set[str] = frozenset()):
        check_known(args, {"ref", "hwnd", "expect_pid", *extra})
        ref = arg_str(args, "ref", max_len=40)
        hwnd, expect_pid = self.bound_window(args)
        return self.resolve(ref, hwnd=hwnd, expect_pid=expect_pid)

    def op_set_value(self, args: dict) -> dict:
        entry = self._resolve_for_effect(args, {"text"})
        text = arg_str(args, "text", max_len=MAX_TEXT)
        self.check_stop()
        return {"value": self.uia().set_value(entry, text)}

    def op_invoke(self, args: dict) -> dict:
        entry = self._resolve_for_effect(args)
        self.check_stop()
        self.uia().invoke(entry)
        return {}

    def op_toggle(self, args: dict) -> dict:
        entry = self._resolve_for_effect(args)
        self.check_stop()
        return {"state": self.uia().toggle(entry)}

    def op_select(self, args: dict) -> dict:
        entry = self._resolve_for_effect(args)
        self.check_stop()
        self.uia().select(entry)
        return {}

    def op_expand(self, args: dict) -> dict:
        expand = arg_bool(args, "expand", True)
        entry = self._resolve_for_effect(args, {"expand"})
        self.check_stop()
        self.uia().expand(entry, expand)
        return {}

    def _send(self, inputs: list, detail: dict) -> None:
        if win32.send_inputs(inputs) != len(inputs):
            raise HandsError("unsupported", "el sistema bloqueó la entrada", attempted=True,
                             detail={**detail, "reason": "input_blocked"})

    def _require_responsive(self, hwnd: int) -> None:
        # A una app colgada la entrada (o un cierre, o SetWindowPos) se le
        # encola y ocurriría más tarde, sin que nadie lo observe; algunas
        # llamadas incluso bloquearían al trabajador. Se rechaza antes del efecto.
        core, _app_pid = self.app_window(hwnd)
        if win32.is_hung(hwnd) or (core and win32.is_hung(core)):
            raise HandsError("timeout", "la aplicación no responde", detail={"reason": "hung"})

    def _prepare_input(self, hwnd: int) -> None:
        """Comprobaciones previas a inyectar entrada (sin efecto todavía)."""
        self.check_stop()
        self.check_cancel()
        self.check_user()
        self._require_responsive(hwnd)
        if win32.modifiers_held():
            raise HandsError("user_input", "el usuario mantiene pulsada una tecla modificadora")

    def _still_target(self, hwnd: int, expect_pid: int, attempted: bool, detail: dict) -> None:
        """Justo antes de cada inyección: parada, cancelación, el usuario, identidad
        (hwnd + pid) y primer plano estricto."""
        self.check_stop(attempted, detail)
        self.check_cancel(attempted, detail)
        self.check_user(attempted, detail)
        if not win32.is_window(hwnd):
            raise HandsError("target_gone", "la ventana ya no existe", attempted=attempted, detail=detail)
        if win32.window_pid(hwnd) != expect_pid:
            raise HandsError("target_changed", "la ventana ya no pertenece al proceso esperado",
                             attempted=attempted, detail=detail)
        if not win32.is_foreground_strict(hwnd):
            raise HandsError("not_foreground", "otra ventana pasó al frente", attempted=attempted, detail=detail)
        if win32.is_hung(hwnd):  # lo que siguiera se encolaría sin que nadie lo observe
            raise HandsError("timeout", "la aplicación dejó de responder", attempted=attempted,
                             detail={**detail, "reason": "hung"})

    def _check_focus(self, attempted: bool, detail: dict,
                     expected: tuple[int, ...] | None = None) -> tuple[int, ...]:
        """Elemento con el foco: nunca una contraseña, y si se da `expected`,
        el mismo elemento. Falla cerrado si UI Automation no lo puede decir."""
        try:
            rid, is_password = self.uia().focus_state()
        except HandsError as exc:
            raise HandsError(exc.code, str(exc), attempted=attempted, detail={**detail, **exc.detail}) from None
        if is_password:
            raise HandsError("policy_denied", "Manos nunca escribe en campos de contraseña", attempted=attempted,
                             detail={**detail, "reason": "password_field"})
        if expected is not None and rid != expected:
            raise HandsError("target_changed", "el foco pasó a otro elemento", attempted=attempted,
                             detail={**detail, "reason": "focus_changed"})
        return rid

    def _canary_mark(self, kind: str) -> int | None:
        guard = self.guard
        if not (guard.watching and guard.running):
            return None
        return guard.tagged_count(kind)

    def _canary_check(self, kind: str, before: int | None, attempted: bool, detail: dict) -> None:
        """La primera entrada etiquetada debe llegar a los ganchos del guardián.
        Si no llega, Windows los quitó (o no se llaman): el guardián está ciego
        y ya no distinguiría al usuario, así que se detiene y se falla cerrado."""
        if before is None:
            return
        if win32.wait_until(lambda: self.guard.tagged_count(kind) > before, CANARY_TIMEOUT_S, 0.005):
            return
        self.guard.mark_blind(kind)
        raise HandsError("unsupported", "el guardián no ve la entrada", attempted=attempted,
                         detail={**detail, "reason": "guard_blind"})

    def op_type_text(self, args: dict) -> dict:
        check_known(args, {"hwnd", "expect_pid", "text", "ref", "caret", "per_char_delay_ms"})
        hwnd = arg_int(args, "hwnd", lo=1)
        expect_pid = arg_int(args, "expect_pid", lo=1)
        text = arg_str(args, "text", max_len=MAX_TEXT, min_len=1)
        ref = arg_str(args, "ref", default=None, max_len=40, nullable=True)
        caret = args.get("caret", "end")
        if caret not in ("end", "keep"):
            raise _bad("caret")
        delay_ms = arg_int(args, "per_char_delay_ms", default=8, lo=0, hi=500)
        chars = normalize_typed_text(text)
        self.validate_window(hwnd, expect_pid)
        entry = None
        if ref is not None:
            entry = self.resolve(ref, hwnd=hwnd, expect_pid=expect_pid)
            if self.uia().is_password(entry):
                raise HandsError("policy_denied", "Manos nunca escribe en campos de contraseña",
                                 detail={"reason": "password_field"})
        self._prepare_input(hwnd)
        self.bring_to_front(hwnd, attempted=False)
        uia = self.uia()
        if entry is not None:
            uia.set_focus(entry)
            if not win32.wait_until(lambda: uia.has_focus(entry), 0.8):
                raise HandsError("verification_failed", "el elemento no tomó el foco")
        total, sent = len(chars), 0
        attempted = False

        def progress() -> dict:
            return {"sent": sent, "total": total}

        focus = self._check_focus(False, progress())
        self._still_target(hwnd, expect_pid, False, progress())
        canary = self._canary_mark("keyboard")
        if caret == "end":
            self._send(win32.chord_inputs(win32.parse_chord("ctrl+end")), progress())
            attempted = True
            self._canary_check("keyboard", canary, True, progress())
            canary = None
        for char in chars:
            # Antes de CADA carácter: identidad, primer plano, el usuario, parada y un
            # foco que sigue siendo el mismo elemento y no es una contraseña
            # (un «\t» o un «\n» dentro del texto pueden mover el foco).
            self._still_target(hwnd, expect_pid, attempted, progress())
            self._check_focus(attempted, progress(), expected=focus)
            if char == "\n":
                inputs = [win32.vk_input(win32.VK_RETURN, up=False), win32.vk_input(win32.VK_RETURN, up=True)]
            elif char == "\t":
                inputs = [win32.vk_input(win32.VK_TAB, up=False), win32.vk_input(win32.VK_TAB, up=True)]
            else:
                inputs = win32.unicode_inputs(char)
            self._send(inputs, progress())
            attempted = True
            sent += 1
            self._canary_check("keyboard", canary, True, progress())
            canary = None
            pause = delay_ms / 1000.0
            if char in FOCUS_MOVING_CHARS:
                pause = max(pause, FOCUS_SETTLE_S)
            if pause:
                time.sleep(pause)
        # Margen para que la app procese la entrada encolada antes de que el
        # núcleo lea el resultado (no es una verificación: esa es la lectura).
        time.sleep(0.06)
        return progress()

    def op_keys(self, args: dict) -> dict:
        check_known(args, {"hwnd", "expect_pid", "keys"})
        hwnd = arg_int(args, "hwnd", lo=1)
        expect_pid = arg_int(args, "expect_pid", lo=1)
        raw = arg_list(args, "keys", str, max_items=50, max_len=64)
        if not raw:
            raise _bad("keys")
        chords = [win32.parse_chord(k) for k in raw]
        for chord in chords:
            reason = win32.chord_denial(chord, self._stop_chord)
            if reason is not None:
                raise HandsError("policy_denied", "ese atajo no se envía nunca", detail={"reason": reason})
        self.validate_window(hwnd, expect_pid)
        self._prepare_input(hwnd)
        self.bring_to_front(hwnd, attempted=False)
        total, sent = len(chords), 0
        canary = self._canary_mark("keyboard")
        for chord in chords:
            detail = {"sent": sent, "total": total}
            self._still_target(hwnd, expect_pid, sent > 0, detail)
            # Un acorde anterior (Tab…) puede haber llevado el foco a una
            # contraseña: se comprueba antes de cada uno.
            self._check_focus(sent > 0, detail)
            self._send(win32.chord_inputs(chord), detail)
            sent += 1
            self._canary_check("keyboard", canary, True, {"sent": sent, "total": total})
            canary = None
            time.sleep(FOCUS_SETTLE_S)
        return {}

    def op_click(self, args: dict) -> dict:
        check_known(args, {"hwnd", "expect_pid", "ref", "point", "capture_id", "button", "double"})
        hwnd = arg_int(args, "hwnd", lo=1)
        expect_pid = arg_int(args, "expect_pid", lo=1)
        ref = arg_str(args, "ref", default=None, max_len=40, nullable=True)
        point_raw = args.get("point")
        capture_id = arg_str(args, "capture_id", default=None, max_len=40, nullable=True)
        button = args.get("button", "left")
        if button not in ("left", "right"):
            raise _bad("button")
        double = arg_bool(args, "double", False)
        point: tuple[int, int] | None = None
        if point_raw is not None:
            if (not isinstance(point_raw, list) or len(point_raw) != 2
                    or any(not isinstance(v, int) or isinstance(v, bool) for v in point_raw)):
                raise _bad("point")
            point = (point_raw[0], point_raw[1])
        if (ref is None) == (point is None):
            raise HandsError("invalid_args", "indica una ref o un punto")
        self.validate_window(hwnd, expect_pid)
        uia = self.uia()
        entry = None
        if ref is not None:
            entry = self.resolve(ref, hwnd=hwnd, expect_pid=expect_pid)
        else:
            current = win32.frame_rect(hwnd)
            if current is None:
                raise HandsError("target_gone", "la ventana ya no existe")
            meta = self._captures.validate_for_click(capture_id, hwnd, current)
            if not current.contains(*point):
                raise HandsError("invalid_args", "el punto está fuera de la ventana")
        self._prepare_input(hwnd)
        self.bring_to_front(hwnd, attempted=False)
        if entry is not None:
            rect = uia.current_rect(entry)
            if rect is None:
                raise HandsError("target_changed", "el elemento no está visible", detail={"reason": "offscreen"})
            candidates = []
            clickable = uia.clickable_point(entry)
            if clickable is not None and rect.contains(*clickable):
                candidates.append(clickable)
            candidates.append(rect.center)
            point = next((p for p in candidates if uia.point_hits(entry, *p)), None)
            if point is None:
                raise HandsError("target_changed", "otro elemento cubre el objetivo", detail={"reason": "covered"})
        else:
            current = win32.frame_rect(hwnd)
            if current != meta.rect:
                raise HandsError("target_changed", "la ventana cambió desde la captura",
                                 detail={"reason": "rect_changed"})
        if point is None:
            raise HandsError("internal", "sin punto de clic")

        def uncovered() -> None:
            if win32.ancestor(win32.window_from_point(*point), win32.GA_ROOT) != hwnd:
                raise HandsError("target_changed", "otra ventana cubre el punto", detail={"reason": "covered"})

        uncovered()
        self._still_target(hwnd, expect_pid, False, {})
        original = win32.cursor_pos()
        virtual = win32.virtual_screen()
        moved = False
        try:
            moved = True  # desde aquí el cursor pudo moverse: siempre se restaura
            canary = self._canary_mark("mouse") if original != point else None
            if win32.send_inputs([win32.mouse_move_input(point[0], point[1], virtual)]) != 1:
                raise HandsError("unsupported", "el sistema bloqueó la entrada",
                                 detail={"reason": "input_blocked"})
            self._canary_check("mouse", canary, False, {})
            if not win32.wait_until(lambda: win32.cursor_pos() == point, 0.2, 0.01):
                raise HandsError("verification_failed", "el cursor no llegó al punto",
                                 detail={"reason": "cursor_mismatch"})
            # Justo antes del botón: nada cubrió el punto, la ventana sigue
            # siendo la misma y al frente, y ni el usuario ni la parada intervinieron
            # (tampoco un Ctrl/Mayús suyo, que convertiría el clic en otro).
            uncovered()
            self._still_target(hwnd, expect_pid, False, {})
            if win32.modifiers_held():
                raise HandsError("user_input", "el usuario mantiene pulsada una tecla modificadora")
            # Si el cursor ya estaba en el punto, el movimiento pudo no llegar a
            # los ganchos: la comprobación del guardián se hace con el botón.
            click_canary = self._canary_mark("mouse") if original == point else None
            self._send([win32.mouse_move_input(point[0], point[1], virtual),
                        *win32.mouse_button_inputs(button)], {})
            self._canary_check("mouse", click_canary, True, {})
            if double:
                # A single SendInput batch gives both presses the same timestamp.
                # Qt then sees two single clicks. Let the first event settle and
                # revalidate before the second press (the first already happened).
                time.sleep(0.04)
                try:
                    self._still_target(hwnd, expect_pid, True, {})
                    uncovered()
                    if win32.modifiers_held() or win32.cursor_pos() != point:
                        raise HandsError("user_input", "La entrada cambió entre los clics.")
                    if entry is not None:
                        uia.revalidate(entry)
                        current_rect = uia.current_rect(entry)
                        if current_rect is None or not current_rect.contains(*point) or not uia.point_hits(entry, *point):
                            raise HandsError("target_changed", "El control cambió entre los clics.")
                    elif win32.frame_rect(hwnd) != meta.rect:
                        raise HandsError("target_changed", "La ventana cambió entre los clics.")
                    self._still_target(hwnd, expect_pid, True, {})
                    second_canary = self._canary_mark("mouse")
                    self._send(win32.mouse_button_inputs(button), {})
                    self._canary_check("mouse", second_canary, True, {})
                except HandsError as error:
                    raise HandsError(error.code, str(error), attempted=True, detail=error.detail) from None
            time.sleep(0.05)
        finally:
            if moved:
                win32.send_inputs([win32.mouse_move_input(original[0], original[1], virtual)])
        return {}


def _safe_detail(detail: dict) -> dict:
    """Solo tipos simples en el detalle de error."""
    out = {}
    for key, value in (detail or {}).items():
        if isinstance(value, (bool, int, float)) or value is None:
            out[str(key)] = value
        elif isinstance(value, str) and len(value) <= 64:
            out[str(key)] = value
        elif isinstance(value, list) and len(value) <= 8 and all(isinstance(v, (int, str)) for v in value):
            out[str(key)] = value
    return out


def main(argv: list[str] | None = None) -> int:
    if os.name != "nt":
        sys.stderr.write("shoko-host: solo Windows\n")
        return 2
    awareness = win32.set_dpi_awareness()  # antes que cualquier otra llamada de ventanas
    parser = argparse.ArgumentParser(prog="asuna.hands.windows.host")
    parser.add_argument("--parent-pid", type=int, required=True)
    ns = parser.parse_args(argv)
    out = sys.stdout.buffer
    sys.stdout = sys.stderr  # un print accidental nunca rompe el protocolo
    host = Host(max(0, ns.parent_pid), out)
    host.dpi_awareness = awareness
    host.run(sys.stdin.buffer)
    return 0


if __name__ == "__main__":
    sys.exit(main())
