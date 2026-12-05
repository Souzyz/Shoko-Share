"""Dobles de los puertos de Manos para las pruebas del núcleo (sin Win32).

Modelan lo mínimo verificable: ventanas con PID, monitores, un árbol de
accesibilidad de la aplicación de prueba, escritura interrumpible por
«intervención del usuario», parada, bloqueo controlado (gates) y procesos.
"""

from __future__ import annotations

import asyncio
import itertools
from dataclasses import dataclass, field, replace

from asuna.hands.models import (
    Capture, HandsError, MonitorInfo, Rect, UiElement, UiSnapshot, WindowInfo,
)
from asuna.hands.ports import CommandResult, ServiceInfo

MON1 = MonitorInfo(1, r"\\.\DISPLAY2", True, Rect(0, 0, 5120, 1440), Rect(0, 0, 5120, 1400), 96, 1.0)
MON2 = MonitorInfo(2, r"\\.\DISPLAY1", False, Rect(5120, 0, 7040, 1080), Rect(5120, 0, 7040, 1040), 144, 1.5)


@dataclass
class _Win:
    info: WindowInfo
    app: str
    value: str = ""
    count_label: str = "Caracteres: 0"
    checked: bool = False


class FakeDesktop:
    def __init__(self, *, monitors=(MON1, MON2)) -> None:
        self._monitors = tuple(monitors)
        self.wins: dict[int, _Win] = {}
        self._hwnd = itertools.count(1000)
        self._pid = itertools.count(5000)
        self.callback = None
        self.stopped = False
        self.protected: set[int] = {1}
        self.started = False
        self.closed = False
        self.calls: list[str] = []
        self.interrupt_after: int | None = None  # simula al usuario a mitad de escribir
        self.type_gate: asyncio.Event | None = None
        self.epoch = 0
        self.guard: dict = {}
        self.foreign_windows: list[WindowInfo] = []
        self.refs: dict[str, int] = {}  # ref → ventana de la instantánea que lo produjo
        self.ignore_toggle = False

    # --- ayuda de pruebas -----------------------------------------------------
    def add_foreign(self, process: str, title: str = "Ventana ajena", monitor: int = 1,
                    protected: bool = False) -> WindowInfo:
        hwnd, pid = next(self._hwnd), next(self._pid)
        info = WindowInfo(hwnd, pid, process, title, "Foreign", Rect(10, 10, 810, 610), monitor,
                          True, False, False, False, protected)
        self.wins[hwnd] = _Win(info, "foreign")
        return info

    def _check(self, hwnd: int, pid: int | None = None) -> _Win:
        win = self.wins.get(hwnd)
        if win is None:
            raise HandsError("target_gone", "ventana cerrada")
        if pid is not None and win.info.pid != pid:
            raise HandsError("target_changed", "otro proceso")
        if win.info.protected or win.info.pid in self.protected:
            raise HandsError("protected_target", "protegida")
        return win

    def _mut(self, op: str) -> None:
        self.calls.append(op)
        if self.stopped:
            raise HandsError("stopped", "parada", attempted=False)

    # --- DesktopPort ------------------------------------------------------------
    async def start(self) -> None:
        self.started = True

    def on_event(self, callback) -> None:
        self.callback = callback

    def emit(self, name: str, data: dict | None = None) -> None:
        if self.callback is not None:
            self.callback(name, data or {})

    async def protect(self, pids) -> None:
        self.protected |= set(pids)

    async def monitors(self):
        return self._monitors

    async def windows(self, *, include_minimized: bool = True):
        out = []
        for w in self.wins.values():
            protected = w.info.protected or w.info.pid in self.protected
            out.append(replace(w.info, protected=protected))
        return tuple(out)

    async def window_info(self, hwnd: int) -> WindowInfo:
        win = self.wins.get(hwnd)
        if win is None:
            raise HandsError("target_gone", "cerrada")
        return replace(win.info, protected=win.info.protected or win.info.pid in self.protected)

    async def folder_path(self, hwnd: int, expect_pid: int) -> str | None:
        self._check(hwnd, expect_pid)
        return None

    async def launch(self, path: str, args=(), cwd=None) -> int:
        self._mut("launch")
        pid = next(self._pid)
        hwnd = next(self._hwnd)
        app = "sample" if "sample_app" in " ".join(args) else path.rsplit("\\", 1)[-1].lower()
        process = "pythonw.exe" if app == "sample" else app
        cls = "ShokoSampleApp" if app == "sample" else "App"
        info = WindowInfo(hwnd, pid, process, "Aplicación de prueba de Shoko" if app == "sample" else app,
                          cls, Rect(100, 100, 740, 520), 1, True, False, False, True, False)
        self.wins[hwnd] = _Win(info, app)
        return pid

    async def wait_window(self, match, timeout_s: float):
        for w in self.wins.values():
            if w.info.pid in match.pids and w.info.hwnd not in match.exclude_hwnds:
                return w.info
        return None

    async def focus(self, hwnd: int, expect_pid: int):
        self._mut("focus")
        win = self._check(hwnd, expect_pid)
        for other in self.wins.values():
            other.info = replace(other.info, foreground=other is win)
        return win.info

    async def place(self, hwnd, expect_pid, *, rect=None, state=None, monitor=None):
        self._mut("place")
        win = self._check(hwnd, expect_pid)
        target = next((m for m in self._monitors if m.index == (monitor or win.info.monitor)), self._monitors[0])
        new_rect = rect or (target.work if state == "maximized" else Rect(
            target.work.left + 50, target.work.top + 50, target.work.left + 50 + win.info.rect.width,
            target.work.top + 50 + win.info.rect.height))
        win.info = replace(win.info, rect=new_rect, monitor=target.index,
                           maximized=state == "maximized", minimized=state == "minimized")
        return win.info

    async def close_window(self, hwnd, expect_pid) -> bool:
        self._mut("close")
        self._check(hwnd, expect_pid)
        del self.wins[hwnd]
        return True

    def _elements(self, win: _Win) -> tuple[UiElement, ...]:
        e = self.epoch
        r = win.info.rect
        return (
            UiElement(f"e{e}.1", win.info.hwnd, "window", win.info.title, "", "ShokoSampleApp", r, True, True,
                      False, False, ("window",)),
            UiElement(f"e{e}.2", win.info.hwnd, "edit", "Texto", "", "Edit", Rect(r.left + 10, r.top + 30, r.right - 10, r.top + 300),
                      True, True, False, False, ("value", "text"), value=win.value, depth=1),
            UiElement(f"e{e}.3", win.info.hwnd, "button", "Contar", "", "Button", Rect(r.left + 10, r.top + 310, r.left + 110, r.top + 340),
                      True, True, False, False, ("invoke",), depth=1),
            UiElement(f"e{e}.4", win.info.hwnd, "text", win.count_label, "", "Static", None, True, False, False, False, (), depth=1),
            UiElement(f"e{e}.5", win.info.hwnd, "checkbox", "Listo", "", "Button", None, True, True, False, False, ("toggle",), depth=1,
                      toggle_state="on" if win.checked else "off"),
        )

    async def snapshot(self, hwnd, expect_pid, *, max_nodes=400, max_depth=14):
        win = self._check(hwnd, expect_pid)
        self.epoch += 1
        elements = self._elements(win)
        for el in elements:
            self.refs[el.ref] = hwnd  # como el anfitrión: cada ref recuerda su ventana
        return UiSnapshot(hwnd, self.epoch, elements)

    def _by_ref(self, ref: str, hwnd: int | None = None, expect_pid: int | None = None) -> tuple[_Win, str]:
        _, index = ref[1:].split(".")
        source = self.refs.get(ref)
        if source is None or source not in self.wins:
            raise HandsError("target_gone", "ref")
        if hwnd is not None and (source != hwnd or (expect_pid is not None
                                                    and self.wins[source].info.pid != expect_pid)):
            raise HandsError("target_changed", "ref de otra ventana", attempted=False)
        return self.wins[source], index

    async def element(self, ref: str, *, hwnd=None, expect_pid=None):
        win, index = self._by_ref(ref, hwnd, expect_pid)
        return self._elements(win)[int(index) - 1]

    async def set_value(self, ref, text, *, hwnd=None, expect_pid=None):
        self._mut("set_value")
        win, _ = self._by_ref(ref, hwnd, expect_pid)
        win.value = text
        return win.value

    async def invoke(self, ref, *, hwnd=None, expect_pid=None):
        self._mut("invoke")
        win, index = self._by_ref(ref, hwnd, expect_pid)
        if index == "3":
            win.count_label = f"Caracteres: {len(win.value)}"

    async def toggle(self, ref, *, hwnd=None, expect_pid=None):
        self._mut("toggle")
        win, _ = self._by_ref(ref, hwnd, expect_pid)
        if not self.ignore_toggle:  # una app puede ignorar el cambio
            win.checked = not win.checked
        return "on" if win.checked else "off"

    async def select(self, ref, *, hwnd=None, expect_pid=None):
        self._mut("select")

    async def expand(self, ref, expand=True, *, hwnd=None, expect_pid=None):
        self._mut("expand")

    async def read_text(self, ref, max_chars=20000, *, hwnd=None, expect_pid=None):
        win, index = self._by_ref(ref, hwnd, expect_pid)
        if index == "4":
            return win.count_label, False
        return win.value, False

    async def type_text(self, hwnd, expect_pid, text, *, ref=None, caret="end", per_char_delay_ms=8):
        self._mut("type_text")
        win = self._check(hwnd, expect_pid)
        if ref is not None:
            self._by_ref(ref, hwnd, expect_pid)
        if self.type_gate is not None:
            await self.type_gate.wait()
        if self.stopped:
            raise HandsError("stopped", "parada", attempted=True, detail={"sent": 0, "total": len(text)})
        if self.interrupt_after is not None and self.interrupt_after < len(text):
            k = self.interrupt_after
            self.interrupt_after = None
            win.value += text[:k]
            self.emit("user_input", {"kind": "mouse", "injected": False})
            raise HandsError("user_input", "intervención", attempted=True, detail={"sent": k, "total": len(text)})
        win.value += text
        return len(text)

    async def keys(self, hwnd, expect_pid, keys):
        self._mut("keys")
        self._check(hwnd, expect_pid)

    async def click(self, hwnd, expect_pid, *, ref=None, point=None, capture_id=None, button="left", double=False):
        self._mut("click")
        self._check(hwnd, expect_pid)
        if ref is not None:
            self._by_ref(ref, hwnd, expect_pid)

    async def capture(self, *, hwnd=None, monitor=None, max_width=1600):
        return Capture("cap1", hwnd, Rect(100, 100, 740, 520), b"\x89PNG", 640, 420, 0.0)

    async def guard_start(self, *, watch_input, hotkey):
        self.guard = {"watch_input": watch_input, "hotkey": hotkey}
        return hotkey is not None

    async def guard_arm(self):
        self.guard["armed"] = self.guard.get("armed", 0) + 1

    async def guard_stop(self):
        self.guard["stopped"] = True

    async def stop(self):
        self.stopped = True

    async def reset_stop(self):
        self.stopped = False

    async def close(self):
        self.closed = True


class FakeBrowser:
    """Navegador propio de Shoko, mínimo: registra la política de envíos."""

    def __init__(self) -> None:
        from asuna.hands.ports import PageInfo

        self.page = PageInfo("tab1", "about:blank", "", "n0")
        self.policies: list[tuple[str, ...]] = []
        self.calls: list[str] = []
        self.next_download = None  # DownloadResult que devolverá download()

    async def ensure(self, *, visible=True):
        return self.page

    async def tabs(self):
        return (self.page,)

    async def navigate(self, url, *, tab_id=None, timeout_s=30.0):
        from asuna.hands.ports import PageInfo

        self.calls.append("navigate")
        self.page = PageInfo("tab1", url, "Página", f"n{len(self.calls)}")
        return self.page

    async def snapshot(self, *, tab_id=None, max_nodes=250):
        from asuna.hands.ports import WebSnapshot

        return WebSnapshot(self.page, ())

    async def click(self, ref):
        from asuna.hands.ports import WebActionResult

        self.calls.append("click")
        return WebActionResult(self.page)

    async def fill(self, ref, text, *, clear=True):
        from asuna.hands.ports import WebActionResult

        return WebActionResult(self.page, value=text)

    async def select_option(self, ref, option):
        from asuna.hands.ports import WebActionResult

        return WebActionResult(self.page)

    async def press(self, key, *, ref=None):
        from asuna.hands.ports import WebActionResult

        return WebActionResult(self.page)

    async def read_text(self, *, ref=None, max_chars=20000):
        return "", False

    async def download(self, *, dest_dir, ref=None, url=None, timeout_s=120.0):
        from asuna.hands.ports import DownloadResult

        self.calls.append("download")
        if self.next_download is None:
            raise HandsError("unsupported", "no en el doble")
        return self.next_download

    async def screenshot(self, *, max_width=1400):
        raise HandsError("unsupported", "no en el doble")

    def set_submit_policy(self, allowed_origins):
        self.policies.append(tuple(allowed_origins))

    def blocked_submissions(self):
        return ()

    async def detach(self):
        pass

    async def close(self):
        pass


class FakeTerminal:
    def __init__(self) -> None:
        self.runs: list[tuple[str, str]] = []
        self.results: list[CommandResult] = []
        self.stopped_owners: list[str] = []
        self.services_: dict[str, ServiceInfo] = {}
        self.gate: asyncio.Event | None = None

    async def run(self, command, *, cwd, timeout_s, shell="powershell", max_output_bytes=262144, owner=""):
        self.runs.append((command, cwd))
        if self.gate is not None:
            await self.gate.wait()
        if self.results:
            return self.results.pop(0)
        return CommandResult(0, False, False, 0.1, "ok", "", False, 4242)

    async def start_service(self, command, *, cwd, ready, timeout_s, shell="powershell", owner="", label=""):
        sid = f"svc{len(self.services_) + 1}"
        info = ServiceInfo(sid, 777, True, True, ready.port, ready.url, "listo", None, label)
        self.services_[sid] = (owner, info)
        return info

    async def service(self, service_id):
        return self.services_[service_id][1]

    async def services(self, owner=None):
        return tuple(i for o, i in self.services_.values() if owner is None or o == owner)

    async def stop_service(self, service_id):
        owner, info = self.services_[service_id]
        self.services_[service_id] = (owner, replace(info, running=False))
        return True

    async def stop_owned(self, owner):
        self.stopped_owners.append(owner)
        count = 0
        for sid, (o, info) in list(self.services_.items()):
            if o == owner and info.running:
                self.services_[sid] = (o, replace(info, running=False))
                count += 1
        if self.gate is not None:
            self.gate.set()
        return count

    async def http_check(self, url, *, timeout_s=10.0):
        return {"status": 200, "title": "Demo", "bytes": 10, "elapsed_ms": 3}

    async def close(self):
        pass


class FakeFiles:
    """Sistema de archivos en memoria con identidad por objeto (file_id)."""

    def __init__(self) -> None:
        import hashlib as _h

        self._h = _h
        self.roots: dict[str, dict[str, dict]] = {}
        self._ids = itertools.count(1)
        self.calls: list[str] = []

    def add(self, root: str, rel: str, content: str = "", *, is_dir: bool = False, mtime: float = 1.7e9) -> None:
        tree = self.roots.setdefault(root.casefold(), {})
        parts = rel.split("/")
        for i in range(1, len(parts)):
            parent = "/".join(parts[:i])
            tree.setdefault(parent, {"dir": True, "data": b"", "id": f"1:{next(self._ids)}", "mtime": mtime})
        tree[rel] = {"dir": is_dir, "data": content.encode("utf-8"), "id": f"1:{next(self._ids)}", "mtime": mtime}

    def tree(self, root: str) -> dict:
        return self.roots.setdefault(root.casefold(), {})

    def _entry(self, rel: str, node: dict):
        from asuna.hands.ports import FileEntry

        return FileEntry(rel, rel.rsplit("/", 1)[-1], node["dir"], len(node["data"]), node["mtime"], node["id"])

    async def list_dir(self, root, rel="", *, max_entries=500):
        tree = self.tree(root)
        rel = "" if rel in (".", "./", ".\\") else rel
        prefix = (rel.strip("/") + "/") if rel else ""
        out = [self._entry(k, v) for k, v in sorted(tree.items())
               if k.startswith(prefix) and "/" not in k[len(prefix):]]
        return tuple(out[:max_entries])

    async def stat(self, root, rel):
        node = self.tree(root).get(rel)
        if node is None:
            raise HandsError("not_found", "no existe")
        return self._entry(rel, node)

    async def read_text(self, root, rel, *, max_bytes=262144):
        node = self.tree(root).get(rel.replace("\\", "/"))
        if node is None or node["dir"]:
            raise HandsError("not_found", "no existe")
        return node["data"].decode("utf-8"), self._h.sha256(node["data"]).hexdigest(), False

    async def write_text(self, root, rel, text, *, expected_sha256):
        from asuna.hands.ports import FileWrite

        self.calls.append("write")
        tree = self.tree(root)
        rel = rel.replace("\\", "/")
        node = tree.get(rel)
        data = text.encode("utf-8")
        if expected_sha256 is None:
            if node is not None:
                raise HandsError("collision", "ya existe")
            self.add(root, rel, text)
            return FileWrite(rel, self._h.sha256(data).hexdigest(), len(data), True, None)
        if node is None or self._h.sha256(node["data"]).hexdigest() != expected_sha256:
            raise HandsError("collision", "cambió", detail={})
        previous = self._h.sha256(node["data"]).hexdigest()
        node["data"] = data
        return FileWrite(rel, self._h.sha256(data).hexdigest(), len(data), False, previous)

    async def mkdir(self, root, rel):
        tree = self.tree(root)
        if rel in tree:
            return False
        self.add(root, rel, is_dir=True)
        return True

    async def move(self, root, src_rel, dst_rel):
        from asuna.hands.ports import FileMove

        self.calls.append("move")
        tree = self.tree(root)
        if src_rel not in tree:
            raise HandsError("not_found", "no existe")
        if dst_rel in tree:
            raise HandsError("collision", "ya existe")
        parent = dst_rel.rsplit("/", 1)[0] if "/" in dst_rel else ""
        if parent and parent not in tree:
            raise HandsError("not_found", "destino sin carpeta")
        node = tree.pop(src_rel)
        tree[dst_rel] = node
        return FileMove(src_rel, dst_rel, node["id"], len(node["data"]), node["dir"])

    async def copy(self, root, src_rel, dst_rel):
        raise HandsError("unsupported", "no en el doble")

    async def trash(self, root, rel):
        self.calls.append("trash")
        node = self.tree(root).pop(rel)
        return self._entry(rel, node)

    async def verify_move(self, root, move):
        tree = self.tree(root)
        dst, src = tree.get(move.dst_rel), tree.get(move.src_rel)
        if dst is not None and dst["id"] == move.file_id and src is None:
            return "done"
        if src is not None and src["id"] == move.file_id and dst is None:
            return "not_done"
        return "unknown"

    async def search(self, root, *, pattern=None, glob=None, max_results=200):
        import fnmatch

        out = []
        for rel, node in self.tree(root).items():
            if node["dir"]:
                continue
            if glob and fnmatch.fnmatch(rel, glob):
                out.append({"rel": rel, "match": "path", "line": None, "excerpt": None})
            elif pattern and pattern.casefold() in node["data"].decode("utf-8").casefold():
                # Como un adaptador descuidado: no filtra credenciales (lo hace el núcleo).
                line = next(t for t in node["data"].decode("utf-8").splitlines()
                            if pattern.casefold() in t.casefold())
                out.append({"rel": rel, "match": "content", "line": 1, "excerpt": line[:200]})
        return tuple(out[:max_results])

    async def close(self):
        pass
