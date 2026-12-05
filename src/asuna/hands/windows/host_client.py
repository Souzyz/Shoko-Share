"""Cliente asíncrono del anfitrión de Windows: implementa `DesktopPort`.

El trabajo bloqueante (UI Automation, Win32, captura, ganchos) vive en el
proceso anfitrión; aquí solo hay E/S asíncrona por tuberías, así que nada
bloquea el hilo de Qt/asyncio.

- Las operaciones con cola se envían DE UNA EN UNA (el anfitrión tiene un
  solo trabajador): así el plazo de cada petición mide su propia ejecución y
  no el tiempo que pasó detrás de otra.
- Cada petición lleva un plazo (`protocol.DEFAULT_TIMEOUTS`, sobrescribible).
  Al vencer se mata el anfitrión, la petición falla con `timeout`
  (`attempted=True` si la operación muta) y se emite `host_exit`.
- Si el anfitrión cierra su salida, todas las peticiones pendientes fallan con
  `host_unavailable` (intentadas si mutaban) y se emite `host_exit`. La
  siguiente petición lo reinicia de forma perezosa; las refs anteriores dejan
  de valer (`target_gone`). Tras reiniciar se vuelven a aplicar los pids
  protegidos, el interruptor de parada (también el que activó el atajo de
  el usuario) y el guardián.
- `stop()` escribe la parada al instante aunque haya otra petición en curso.
- Si se cancela una petición en vuelo, se envía `cancel` con su id (y `stop`
  si muta: la parada queda activa hasta `reset_stop()`); la siguiente petición
  y `reset_stop()` esperan (acotado por el plazo de la cancelada) a que el
  anfitrión la termine, así nada se ejecuta detrás de un efecto abandonado.
- `close()` es idempotente: `shutdown` con plazo corto, después `kill`.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import os
import sys
import time
from collections import deque
from typing import Any, Literal

from asuna.hands.models import (ERROR_CODES, Capture, HandsError, MonitorInfo, Rect, UiElement,
                                UiSnapshot, WindowInfo)
from asuna.hands.ports import EventCallback, WindowMatch
from asuna.hands.windows.protocol import (DEFAULT_TIMEOUTS, FALLBACK_TIMEOUT_S, IMMEDIATE_OPS,
                                          MUTATING_OPS, PROTOCOL_VERSION)

logger = logging.getLogger("asuna.hands.windows.host_client")

CREATE_NO_WINDOW = 0x08000000
READ_LIMIT = 96 * 1024 * 1024
_SECRET_MARKERS = ("API_KEY", "TOKEN", "SECRET", "PASSWORD", "MASTER_KEY")
_CLOSE_SHUTDOWN_TIMEOUT_S = 2.0
_EXIT_WAIT_S = 3.0


def scrub_env(env: dict[str, str]) -> dict[str, str]:
    """Entorno del anfitrión sin ASUNA_* ni nada que parezca un secreto."""
    out: dict[str, str] = {}
    for key, value in env.items():
        upper = key.upper()
        if upper.startswith("ASUNA_") or any(marker in upper for marker in _SECRET_MARKERS):
            continue
        out[key] = value
    out["PYTHONIOENCODING"] = "utf-8"
    return out


# --- Conversión de resultados ------------------------------------------------------


def _bad_reply() -> HandsError:
    return HandsError("internal", "respuesta inválida del anfitrión")


def _rect(value: Any) -> Rect:
    if not isinstance(value, list) or len(value) != 4:
        raise _bad_reply()
    return Rect.from_list(value)


def window_from_dict(d: Any) -> WindowInfo:
    try:
        return WindowInfo(
            hwnd=int(d["hwnd"]), pid=int(d["pid"]), process=str(d["process"]), title=str(d["title"]),
            class_name=str(d["class_name"]), rect=_rect(d["rect"]), monitor=int(d["monitor"]),
            visible=bool(d["visible"]), minimized=bool(d["minimized"]), maximized=bool(d["maximized"]),
            foreground=bool(d["foreground"]), protected=bool(d["protected"]),
            # Proceso que pinta el contenido en los marcos compartidos (0/"" si es el mismo).
            app_pid=int(d.get("app_pid") or 0), app_process=str(d.get("app_process") or ""),
        )
    except (KeyError, TypeError, ValueError, AttributeError):
        raise _bad_reply() from None


def monitor_from_dict(d: Any) -> MonitorInfo:
    try:
        return MonitorInfo(index=int(d["index"]), device=str(d["device"]), primary=bool(d["primary"]),
                           rect=_rect(d["rect"]), work=_rect(d["work"]), dpi=int(d["dpi"]),
                           scale=float(d["scale"]))
    except (KeyError, TypeError, ValueError):
        raise _bad_reply() from None


TOGGLE_STATE_VALUES = frozenset({"on", "off", "indeterminate"})
EXPAND_STATE_VALUES = frozenset({"collapsed", "expanded", "partially_expanded", "leaf"})


def element_from_dict(d: Any) -> UiElement:
    try:
        value = d.get("value")
        toggle_state = d.get("toggle_state")
        selected, expand_state = d.get("selected"), d.get("expand_state")
        return UiElement(
            ref=str(d["ref"]), hwnd=int(d["hwnd"]), role=str(d["role"]), name=str(d["name"]),
            automation_id=str(d["automation_id"]), class_name=str(d["class_name"]),
            rect=_rect(d["rect"]) if d.get("rect") is not None else None, enabled=bool(d["enabled"]),
            focusable=bool(d["focusable"]), focused=bool(d["focused"]), offscreen=bool(d["offscreen"]),
            patterns=tuple(str(p) for p in d["patterns"]), value=str(value) if value is not None else None,
            is_password=bool(d["is_password"]), depth=int(d.get("depth", 0)),
            parent=str(d["parent"]) if d.get("parent") is not None else None,
            # Solo los tres estados cerrados; cualquier otra cosa = no se sabe.
            toggle_state=toggle_state if toggle_state in TOGGLE_STATE_VALUES else None,
            selected=selected if isinstance(selected, bool) else None,
            expand_state=expand_state if expand_state in EXPAND_STATE_VALUES else None,
        )
    except (KeyError, TypeError, ValueError, AttributeError):
        raise _bad_reply() from None


def ref_epoch(ref: str) -> int | None:
    if not isinstance(ref, str) or not ref.startswith("e") or "." not in ref:
        return None
    head = ref[1:].split(".", 1)[0]
    return int(head) if head.isdigit() else None


class WindowsHost:
    """Adaptador de escritorio de Windows (anfitrión en proceso aparte)."""

    def __init__(self, *, python: str = sys.executable, parent_pid: int | None = None,
                 timeouts: dict | None = None) -> None:
        self._python = python
        self._parent_pid = parent_pid if parent_pid is not None else os.getpid()
        self._timeouts: dict[str, float] = {**DEFAULT_TIMEOUTS, **(timeouts or {})}
        self._proc: asyncio.subprocess.Process | None = None
        self._generation = 0
        self._reader_task: asyncio.Task | None = None
        self._stderr_task: asyncio.Task | None = None
        self._pending: dict[int, tuple[str, asyncio.Future, int]] = {}
        self._next_id = 1
        self._write_lock = asyncio.Lock()
        self._start_lock = asyncio.Lock()
        # Una operación con cola a la vez (el anfitrión tiene un solo trabajador).
        self._op_lock = asyncio.Lock()
        # Petición cancelada por el llamador que el anfitrión aún termina.
        self._orphan: asyncio.Future | None = None
        self._callback: EventCallback | None = None
        self._closed = False
        self._closing = False
        self._protected: tuple[int, ...] = ()
        self._guard_config: dict[str, Any] | None = None
        self._stop_requested = False
        self._stop_seq = 0  # crece con cada parada (de Shoko, del atajo o por cancelación)
        self._epochs: set[int] = set()
        self._exit_emitted: set[int] = set()
        self._timed_out: set[int] = set()
        self.host_pid: int | None = None
        self.stderr_tail: deque[str] = deque(maxlen=20)  # diagnóstico local; nunca se registra

    # --- ciclo de vida ---------------------------------------------------------------

    def _build_command(self) -> list[str]:
        if os.name != "nt":
            raise HandsError("unavailable_platform", "Manos de escritorio solo existe en Windows")
        return [self._python, "-X", "utf8", "-u", "-m", "asuna.hands.windows.host",
                "--parent-pid", str(self._parent_pid)]

    def _alive(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    def on_event(self, callback: EventCallback | None) -> None:
        self._callback = callback

    async def start(self) -> None:
        async with self._start_lock:
            self._closed = False
            self._closing = False
            await self._ensure_started_locked()

    async def _ensure_started_locked(self) -> None:
        if self._alive():
            return
        old = self._proc
        if old is not None:
            await self._teardown(old)
        command = self._build_command()
        kwargs: dict[str, Any] = {}
        if os.name == "nt":
            kwargs["creationflags"] = CREATE_NO_WINDOW
        try:
            proc = await asyncio.create_subprocess_exec(
                *command, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, env=scrub_env(dict(os.environ)), limit=READ_LIMIT, **kwargs)
        except OSError:
            raise HandsError("host_unavailable", "no se pudo iniciar el anfitrión") from None
        self._generation += 1
        generation = self._generation
        self._proc = proc
        self._epochs = set()
        self.host_pid = None
        self._reader_task = asyncio.create_task(self._read_loop(proc, generation))
        self._stderr_task = asyncio.create_task(self._drain_stderr(proc))
        try:
            hello = await self._call(proc, generation, "hello", {})
            if hello.get("version") != PROTOCOL_VERSION:
                raise HandsError("host_unavailable", "versión de protocolo incompatible")
            self.host_pid = int(hello.get("pid") or 0) or None
            if self._protected:
                await self._call(proc, generation, "protect", {"pids": list(self._protected)})
            if self._stop_requested:
                await self._call(proc, generation, "stop", {})
            if self._guard_config is not None:
                await self._call(proc, generation, "guard_start", dict(self._guard_config))
        except BaseException:
            await asyncio.shield(self._teardown(proc))
            raise

    async def close(self) -> None:
        if self._closed and self._proc is None:
            return
        self._closed = True
        self._closing = True
        proc = self._proc
        try:
            if proc is not None and proc.returncode is None:
                with contextlib.suppress(HandsError, OSError, ConnectionError):
                    await self._call(proc, self._generation, "shutdown", {},
                                     timeout=_CLOSE_SHUTDOWN_TIMEOUT_S, on_timeout_kill=False)
        finally:
            if proc is not None:
                await asyncio.shield(self._teardown(proc))
            self._proc = None
            # Con el anfitrión fuera, una petición abandonada ya falló: su drenaje acaba ya.
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._settle_orphan(), 1.0)

    async def _teardown(self, proc: asyncio.subprocess.Process) -> None:
        """Cierra un proceso anfitrión: espera acotada, `kill` y tareas fuera."""
        try:
            if proc.returncode is None:
                try:
                    await asyncio.wait_for(proc.wait(), _EXIT_WAIT_S if self._closing else 0.2)
                except asyncio.TimeoutError:
                    with contextlib.suppress(ProcessLookupError, OSError):
                        proc.kill()
                    with contextlib.suppress(asyncio.TimeoutError):
                        await asyncio.wait_for(proc.wait(), _EXIT_WAIT_S)
        finally:
            if proc.stdin is not None:
                with contextlib.suppress(Exception):
                    proc.stdin.close()
            if self._proc is proc:
                for task in (self._reader_task, self._stderr_task):
                    if task is not None and not task.done():
                        task.cancel()
                for task in (self._reader_task, self._stderr_task):
                    if task is not None:
                        with contextlib.suppress(BaseException):
                            await asyncio.wait_for(task, 1.0)
                self._fail_pending(self._generation, "host_unavailable")

    # --- transporte ---------------------------------------------------------------------

    async def _request(self, op: str, args: dict, *, timeout: float | None = None) -> dict:
        if self._closed:
            raise HandsError("host_unavailable", "el anfitrión está cerrado")
        async with self._op_lock:
            await self._settle_orphan()
            async with self._start_lock:
                if self._closed:
                    raise HandsError("host_unavailable", "el anfitrión está cerrado")
                await self._ensure_started_locked()
                proc, generation = self._proc, self._generation
            assert proc is not None
            return await self._call(proc, generation, op, args, timeout=timeout)

    async def _settle_orphan(self) -> None:
        """Espera (sin cancelarla) a que termine la petición abandonada; su
        propio plazo la acota: al vencer, el anfitrión se mata."""
        task = self._orphan
        if task is not None and not task.done():
            await asyncio.wait({task})
        if self._orphan is task:
            self._orphan = None

    def _abandon(self, proc: asyncio.subprocess.Process, generation: int, rid: int, op: str,
                 future: asyncio.Future, deadline: float) -> None:
        """El llamador canceló una petición YA enviada: el anfitrión recibe
        `cancel` (y `stop` si muta, que queda hasta `reset_stop`) y un drenaje
        en segundo plano espera su respuesta antes de dejar pasar otra."""
        if (op in IMMEDIATE_OPS or future.done() or proc.returncode is not None
                or proc.stdin is None):
            self._pending.pop(rid, None)
            self._discard(future)
            return
        messages = [{"id": self._take_id(), "op": "cancel", "args": {"id": rid}}]
        if op in MUTATING_OPS:
            self._stop_requested = True
            self._stop_seq += 1
            messages.append({"id": self._take_id(), "op": "stop", "args": {}})
        with contextlib.suppress(Exception):
            for message in messages:
                proc.stdin.write(json.dumps(message, ensure_ascii=True, separators=(",", ":")).encode("ascii")
                                 + b"\n")
        self._orphan = asyncio.ensure_future(self._drain(proc, generation, rid, op, future, deadline))

    async def _drain(self, proc: asyncio.subprocess.Process, generation: int, rid: int, op: str,
                     future: asyncio.Future, deadline: float) -> None:
        loop = asyncio.get_running_loop()
        try:
            await asyncio.wait_for(asyncio.shield(future), max(0.0, deadline - loop.time()))
        except asyncio.TimeoutError:
            self._pending.pop(rid, None)
            self._discard(future)
            logger.warning("anfitrión de Manos: plazo vencido en %s (cancelada)", op)
            await self._kill_after_timeout(proc, generation)
        except asyncio.CancelledError:
            if not future.cancelled():
                raise
        except Exception:  # noqa: BLE001 - la respuesta de una petición abandonada no importa
            pass
        finally:
            if future.done() and not future.cancelled():
                future.exception()

    async def _call(self, proc: asyncio.subprocess.Process, generation: int, op: str, args: dict, *,
                    timeout: float | None = None, on_timeout_kill: bool = True) -> dict:
        loop = asyncio.get_running_loop()
        rid = self._take_id()
        future: asyncio.Future = loop.create_future()
        self._pending[rid] = (op, future, generation)
        line = json.dumps({"id": rid, "op": op, "args": args}, ensure_ascii=True,
                          separators=(",", ":")).encode("ascii") + b"\n"
        try:
            async with self._write_lock:
                if proc.stdin is None or proc.returncode is not None:
                    raise ConnectionError
                proc.stdin.write(line)
                await proc.stdin.drain()
        except (ConnectionError, OSError, RuntimeError):
            self._pending.pop(rid, None)
            self._discard(future)
            raise HandsError("host_unavailable", "el anfitrión no está disponible") from None
        except asyncio.CancelledError:
            self._pending.pop(rid, None)
            self._discard(future)
            raise
        limit = timeout if timeout is not None else self._timeouts.get(op, FALLBACK_TIMEOUT_S)
        deadline = loop.time() + limit
        try:
            return await asyncio.wait_for(asyncio.shield(future), limit)
        except asyncio.TimeoutError:
            self._pending.pop(rid, None)
            self._discard(future)
            logger.warning("anfitrión de Manos: plazo vencido en %s", op)
            if on_timeout_kill:
                await asyncio.shield(self._kill_after_timeout(proc, generation))
            raise HandsError("timeout", "el anfitrión no respondió a tiempo",
                             attempted=op in MUTATING_OPS) from None
        except asyncio.CancelledError:
            self._abandon(proc, generation, rid, op, future, deadline)
            raise

    def _take_id(self) -> int:
        rid = self._next_id
        self._next_id += 1
        return rid

    @staticmethod
    def _discard(future: asyncio.Future) -> None:
        if future.done() and not future.cancelled():
            future.exception()  # marca la excepción como leída
        elif not future.done():
            future.cancel()

    async def _kill_after_timeout(self, proc: asyncio.subprocess.Process, generation: int) -> None:
        self._timed_out.add(generation)  # el lector verá EOF, pero la causa es el plazo
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError, OSError):
                proc.kill()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(proc.wait(), _EXIT_WAIT_S)
        self._fail_pending(generation, "host_unavailable")
        self._emit_exit(generation, "timeout", proc.returncode)

    def _fail_pending(self, generation: int, code: str) -> None:
        for rid, (op, future, gen) in list(self._pending.items()):
            if gen != generation:
                continue
            self._pending.pop(rid, None)
            if not future.done():
                future.set_exception(HandsError(code, "el anfitrión terminó", attempted=op in MUTATING_OPS))
                future.exception()

    def _emit_exit(self, generation: int, reason: str, returncode: int | None) -> None:
        if generation in self._exit_emitted or self._closing:
            return
        self._exit_emitted.add(generation)
        if generation in self._timed_out:
            reason = "timeout"
        self._dispatch("host_exit", {"reason": reason, "returncode": returncode})

    def _dispatch(self, name: str, data: dict) -> None:
        callback = self._callback
        if callback is None:
            return
        try:
            callback(name, data if isinstance(data, dict) else {})
        except Exception:  # noqa: BLE001 - el callback nunca rompe el lector
            logger.debug("callback de eventos de Manos falló: %s", name)

    async def _read_loop(self, proc: asyncio.subprocess.Process, generation: int) -> None:
        stdout = proc.stdout
        try:
            while stdout is not None:
                try:
                    line = await stdout.readline()
                except (ValueError, asyncio.LimitOverrunError):
                    with contextlib.suppress(ProcessLookupError, OSError):
                        proc.kill()
                    break
                if not line:
                    break
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                if "id" in msg:
                    entry = self._pending.pop(msg.get("id"), None) if isinstance(msg.get("id"), int) else None
                    if entry is None:
                        continue
                    op, future, _gen = entry
                    if future.done():
                        continue
                    if msg.get("ok") is True:
                        result = msg.get("result")
                        future.set_result(result if isinstance(result, dict) else {})
                    else:
                        future.set_exception(self._error_from(msg.get("error"), op))
                elif isinstance(msg.get("event"), str):
                    data = msg.get("data")
                    if msg["event"] == "hotkey" and generation == self._generation:
                        # El atajo del usuario activó la parada en el anfitrión: el
                        # cliente la recuerda para volver a aplicarla si el
                        # anfitrión se reinicia y para que un `reset_stop`
                        # pedido antes no la borre.
                        self._stop_requested = True
                        self._stop_seq += 1
                    self._dispatch(msg["event"], data if isinstance(data, dict) else {})
        finally:
            # Primero la salida del proceso (acotada), para que quien reciba el
            # fallo vea ya un anfitrión muerto y el siguiente pedido lo reinicie.
            if proc.returncode is None:
                with contextlib.suppress(asyncio.TimeoutError, asyncio.CancelledError):
                    await asyncio.wait_for(asyncio.shield(proc.wait()), 1.0)
            self._fail_pending(generation, "host_unavailable")
            self._emit_exit(generation, "eof", proc.returncode)

    async def _drain_stderr(self, proc: asyncio.subprocess.Process) -> None:
        stderr = proc.stderr
        if stderr is None:
            return
        with contextlib.suppress(Exception):
            while True:
                line = await stderr.readline()
                if not line:
                    return
                self.stderr_tail.append(line[:200].decode("utf-8", "replace").rstrip())

    @staticmethod
    def _error_from(error: Any, op: str) -> HandsError:
        if not isinstance(error, dict):
            return HandsError("internal", "respuesta inválida del anfitrión", attempted=op in MUTATING_OPS)
        code = error.get("code")
        if code not in ERROR_CODES:
            code = "internal"
        message = error.get("message")
        detail = error.get("detail")
        return HandsError(code, message[:200] if isinstance(message, str) else code,
                          attempted=bool(error.get("attempted", op in MUTATING_OPS)),
                          detail=detail if isinstance(detail, dict) else {})

    # --- DesktopPort ------------------------------------------------------------------------

    async def protect(self, pids: tuple[int, ...]) -> None:
        self._protected = tuple(sorted({int(p) for p in pids if int(p) > 0}))
        await self._request("protect", {"pids": list(self._protected)})

    async def monitors(self) -> tuple[MonitorInfo, ...]:
        result = await self._request("monitors", {})
        return tuple(monitor_from_dict(m) for m in result.get("monitors", []))

    async def windows(self, *, include_minimized: bool = True,
                      include_protected: bool = False) -> tuple[WindowInfo, ...]:
        result = await self._request("windows", {"include_minimized": bool(include_minimized),
                                                 "include_protected": bool(include_protected)})
        return tuple(window_from_dict(w) for w in result.get("windows", []))

    async def window_info(self, hwnd: int) -> WindowInfo:
        result = await self._request("window_info", {"hwnd": int(hwnd)})
        return window_from_dict(result.get("window"))

    async def launch(self, path: str, args: tuple[str, ...] = (), cwd: str | None = None) -> int:
        result = await self._request("launch", {"path": path, "args": list(args), "cwd": cwd})
        return int(result["pid"])

    async def folder_path(self, hwnd: int, expect_pid: int) -> str | None:
        from asuna.hands.context import same_window
        from asuna.hands.windows.explorer import folder_of
        before = await self.window_info(hwnd)
        if before.pid != expect_pid or before.effective_process != "explorer.exe" \
                or before.class_name != "CabinetWClass" or before.protected:
            raise HandsError("target_changed", "La ventana ya no es la del Explorador elegido.")
        folder = await asyncio.to_thread(folder_of, hwnd, before.title)
        after = await self.window_info(hwnd)
        if not same_window(before, after) or after.protected:
            raise HandsError("target_changed", "El Explorador cambió durante la observación.")
        if before.title != after.title:
            return None  # puede estar terminando de navegar: observar otra vez
        return folder

    async def wait_window(self, match: WindowMatch, timeout_s: float) -> WindowInfo | None:
        timeout_s = max(0.0, min(float(timeout_s), 120.0))
        args = {"pids": list(match.pids), "process_names": [n.lower() for n in match.process_names],
                "class_names": list(match.class_names), "title_contains": match.title_contains,
                "exclude_hwnds": list(match.exclude_hwnds), "timeout_s": timeout_s}
        limit = max(self._timeouts.get("wait_window", FALLBACK_TIMEOUT_S), timeout_s + 5.0)
        result = await self._request("wait_window", args, timeout=limit)
        window = result.get("window")
        return window_from_dict(window) if window is not None else None

    async def focus(self, hwnd: int, expect_pid: int) -> WindowInfo:
        result = await self._request("focus", {"hwnd": int(hwnd), "expect_pid": int(expect_pid)})
        return window_from_dict(result.get("window"))

    async def place(self, hwnd: int, expect_pid: int, *, rect: Rect | None = None,
                    state: Literal["normal", "maximized", "minimized"] | None = None,
                    monitor: int | None = None) -> WindowInfo:
        result = await self._request("place", {
            "hwnd": int(hwnd), "expect_pid": int(expect_pid),
            "rect": rect.to_list() if rect is not None else None, "state": state, "monitor": monitor})
        return window_from_dict(result.get("window"))

    async def close_window(self, hwnd: int, expect_pid: int) -> bool:
        result = await self._request("close", {"hwnd": int(hwnd), "expect_pid": int(expect_pid)})
        return bool(result.get("closed"))

    async def snapshot(self, hwnd: int, expect_pid: int, *, max_nodes: int = 400,
                       max_depth: int = 14) -> UiSnapshot:
        result = await self._request("snapshot", {"hwnd": int(hwnd), "expect_pid": int(expect_pid),
                                                  "max_nodes": int(max_nodes), "max_depth": int(max_depth)})
        epoch = int(result.get("epoch", 0))
        # Las épocas del anfitrión derivan del reloj: una ref de un anfitrión
        # anterior nunca coincide con una del actual, y el anfitrión revalida.
        self._epochs.add(epoch)
        elements = tuple(element_from_dict(e) for e in result.get("elements", []))
        return UiSnapshot(hwnd=int(hwnd), epoch=epoch, elements=elements,
                          truncated=bool(result.get("truncated")))

    def _check_ref(self, ref: str) -> None:
        epoch = ref_epoch(ref)
        if epoch is None:
            raise HandsError("invalid_args", "ref inválida")
        if epoch not in self._epochs or not self._alive():
            raise HandsError("target_gone", "la ref es de una observación anterior")

    @staticmethod
    def _bound(args: dict, hwnd: int | None, expect_pid: int | None) -> dict:
        """Liga una operación por ref a su ventana: el anfitrión exige que la
        ref salga de una instantánea de ESA ventana y de ese proceso."""
        if hwnd is not None:
            args["hwnd"] = int(hwnd)
        if expect_pid is not None:
            args["expect_pid"] = int(expect_pid)
        return args

    async def element(self, ref: str, *, hwnd: int | None = None, expect_pid: int | None = None) -> UiElement:
        self._check_ref(ref)
        result = await self._request("element", self._bound({"ref": ref}, hwnd, expect_pid))
        return element_from_dict(result.get("element"))

    async def set_value(self, ref: str, text: str, *, hwnd: int | None = None,
                        expect_pid: int | None = None) -> str:
        self._check_ref(ref)
        result = await self._request("set_value", self._bound({"ref": ref, "text": text}, hwnd, expect_pid))
        return str(result.get("value", ""))

    async def invoke(self, ref: str, *, hwnd: int | None = None, expect_pid: int | None = None) -> None:
        self._check_ref(ref)
        await self._request("invoke", self._bound({"ref": ref}, hwnd, expect_pid))

    async def toggle(self, ref: str, *, hwnd: int | None = None, expect_pid: int | None = None) -> str:
        self._check_ref(ref)
        result = await self._request("toggle", self._bound({"ref": ref}, hwnd, expect_pid))
        return str(result.get("state", ""))

    async def select(self, ref: str, *, hwnd: int | None = None, expect_pid: int | None = None) -> None:
        self._check_ref(ref)
        await self._request("select", self._bound({"ref": ref}, hwnd, expect_pid))

    async def expand(self, ref: str, expand: bool = True, *, hwnd: int | None = None,
                     expect_pid: int | None = None) -> None:
        self._check_ref(ref)
        await self._request("expand", self._bound({"ref": ref, "expand": bool(expand)}, hwnd, expect_pid))

    async def read_text(self, ref: str, max_chars: int = 20_000, *, hwnd: int | None = None,
                        expect_pid: int | None = None) -> tuple[str, bool]:
        self._check_ref(ref)
        result = await self._request("read_text", self._bound({"ref": ref, "max_chars": int(max_chars)},
                                                              hwnd, expect_pid))
        return str(result.get("text", "")), bool(result.get("truncated"))

    async def type_text(self, hwnd: int, expect_pid: int, text: str, *, ref: str | None = None,
                        caret: Literal["end", "keep"] = "end", per_char_delay_ms: int = 8) -> int:
        if ref is not None:
            self._check_ref(ref)
        # Cada carácter cuesta ~10-13 ms además de su pausa (se revalida la
        # ventana y el elemento con el foco antes de cada uno; medido en esta
        # máquina): el plazo deja margen para no matar una escritura sana.
        limit = max(self._timeouts.get("type_text", FALLBACK_TIMEOUT_S),
                    len(text) * (max(0, per_char_delay_ms) + 30) / 1000.0 + 30.0)
        result = await self._request("type_text", {
            "hwnd": int(hwnd), "expect_pid": int(expect_pid), "text": text, "ref": ref, "caret": caret,
            "per_char_delay_ms": int(per_char_delay_ms)}, timeout=limit)
        return int(result.get("sent", 0))

    async def keys(self, hwnd: int, expect_pid: int, keys: tuple[str, ...]) -> None:
        # Traer al frente (≈3 s como mucho) + pausa y comprobaciones por acorde.
        limit = max(self._timeouts.get("keys", FALLBACK_TIMEOUT_S), len(keys) * 0.2 + 10.0)
        await self._request("keys", {"hwnd": int(hwnd), "expect_pid": int(expect_pid), "keys": list(keys)},
                            timeout=limit)

    async def click(self, hwnd: int, expect_pid: int, *, ref: str | None = None,
                    point: tuple[int, int] | None = None, capture_id: str | None = None,
                    button: Literal["left", "right"] = "left", double: bool = False) -> None:
        if ref is not None:
            self._check_ref(ref)
        await self._request("click", {
            "hwnd": int(hwnd), "expect_pid": int(expect_pid), "ref": ref,
            "point": [int(point[0]), int(point[1])] if point is not None else None,
            "capture_id": capture_id, "button": button, "double": bool(double)})

    async def capture(self, *, hwnd: int | None = None, monitor: int | None = None,
                      max_width: int = 1600) -> Capture:
        result = await self._request("capture", {"hwnd": hwnd, "monitor": monitor, "max_width": int(max_width)})
        try:
            png = base64.b64decode(result["png_b64"], validate=True)
            return Capture(capture_id=str(result["capture_id"]), hwnd=hwnd, rect=_rect(result["rect"]),
                           png=png, width=int(result["width"]), height=int(result["height"]),
                           taken_monotonic=time.monotonic())
        except (KeyError, TypeError, ValueError):
            raise _bad_reply() from None

    async def guard_start(self, *, watch_input: bool, hotkey: str | None) -> bool:
        config = {"watch_input": bool(watch_input), "hotkey": hotkey}
        result = await self._request("guard_start", config)
        self._guard_config = config
        return bool(result.get("hotkey_registered"))

    async def guard_arm(self) -> None:
        await self._request("guard_arm", {})

    async def guard_status(self) -> dict[str, Any]:
        result = await self._request("guard_status", {})
        return {"input_since_arm": bool(result.get("input_since_arm")),
                "last_input_kind": result.get("last_input_kind"),
                "running": bool(result.get("running")), "failed": bool(result.get("failed"))}

    async def guard_stop(self) -> None:
        self._guard_config = None
        if self._alive():
            await self._request("guard_stop", {})

    async def stop(self) -> None:
        """Parada inmediata: no espera a la petición en curso."""
        self._stop_requested = True
        self._stop_seq += 1
        proc = self._proc
        if proc is None or proc.returncode is not None:
            return
        with contextlib.suppress(HandsError):
            await self._call(proc, self._generation, "stop", {}, timeout=self._timeouts.get("stop", 5.0))

    async def reset_stop(self) -> None:
        """Quita la parada cuando ya no queda nada en curso en el anfitrión
        (tampoco una petición cancelada que aún termina). Si mientras tanto
        llegó otra parada (de Shoko o del atajo del usuario), esa gana y la parada
        sigue activa."""
        seq = self._stop_seq
        async with self._op_lock:
            await self._settle_orphan()
            if self._stop_seq != seq:
                return
            self._stop_requested = False
            proc = self._proc
            if proc is not None and proc.returncode is None and not self._closed:
                await self._call(proc, self._generation, "reset_stop", {})
