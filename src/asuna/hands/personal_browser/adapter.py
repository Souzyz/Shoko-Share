"""Motor DOM de Manos limitado a las pestañas compartidas explícitamente.

No descubre perfiles, arranca procesos ni cierra el navegador del usuario.
La extensión es la autoridad de selección; un corte no cambia de pestaña.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import mimetypes
import os
from pathlib import Path
import re
import shutil
import tempfile
from urllib.parse import unquote, urlsplit

from asuna.hands.cdp.browser import (ShokoBrowser, _Session, validate_navigation_url,
                                     _move_download, _hash_file, _remove_tree_bounded, prepare_download_directory)
from asuna.hands.cdp.client import CdpConnection
from asuna.hands.cdp.websocket import WebSocketClosed
from asuna.hands.models import HandsError
from asuna.hands.ports import PageInfo, DownloadResult
from .protocol import packet, parse, size_of, state_path


class NativeWire:
    def __init__(self, reader, writer):
        self.reader, self.writer = reader, writer
        self.before_fail = None
        self.policy = None

    @classmethod
    async def connect(cls, path=None, *, probe=False):
        writer = None
        try:
            state = json.loads((path or state_path()).read_text("utf-8"))
            port, token = state["port"], state["token"]
            if state.get("version") != 1 or type(port) is not int or not 1 <= port <= 65535 \
                    or not isinstance(token, str) or len(token) != 64:
                raise ValueError()
            async with asyncio.timeout(3):
                reader, writer = await asyncio.open_connection("127.0.0.1", port)
                wire = cls(reader, writer)
                await wire.send_text(json.dumps({"token": token, "probe": probe}))
                if json.loads(await wire.recv()) != {"ready": True}:
                    raise ValueError()
                return wire
        except (OSError, KeyError, ValueError, TimeoutError, WebSocketClosed):
            if writer is not None:
                writer.close()
            raise HandsError("browser_unavailable", "Conecta una pestaña desde la extensión Manos de Shoko en tu navegador.",
                             detail={"reason": "personal_browser_disconnected"}) from None

    async def send_text(self, text):
        try:
            value = json.loads(text)
            if self.policy is not None:
                value["submitPolicy"] = self.policy()
            self.writer.write(packet(value, 1024 * 1024))
            await self.writer.drain()
        except (OSError, ValueError):
            self.abort()
            raise WebSocketClosed(None, "disconnected") from None

    async def recv(self):
        try:
            size = size_of(await self.reader.readexactly(4))
            return json.dumps(parse(await self.reader.readexactly(size)), ensure_ascii=False)
        except (OSError, ValueError, EOFError):
            raise WebSocketClosed(None, "disconnected") from None

    def abort(self):
        self.writer.close()

    async def close(self, *, timeout_s=3):
        self.writer.close()
        with contextlib.suppress(OSError, TimeoutError):
            async with asyncio.timeout(timeout_s):
                await self.writer.wait_closed()


class PersonalBrowser(ShokoBrowser):
    personal = True

    @property
    def popup_control(self):
        return bool(self._debugging_port_file)

    def __init__(self, *, connection_path=None, debugging_port_file=None):
        # Se reutilizan referencias, observación, escritura y revalidación DOM,
        # nunca el lanzamiento ni la propiedad de procesos del adaptador CDP.
        super().__init__(profile_dir="unused-personal-browser")
        self._connection_path = connection_path
        self._task_selected = False
        from .configuration import read_configuration
        self._popup_configuration = Path(connection_path or state_path()).with_name("popup-connection.json")
        saved = read_configuration(self._popup_configuration)
        self._debugging_port_file = ((None if saved.get("disabled") else Path(saved["port_file"]))
                                     if saved else debugging_port_file)
        self._popup_browser = saved.get("browser", "opera_gx") if saved else "opera_gx"
        self._popup_jobs = set()
        self._popup_error = None
        self._connection_handler = None

    def set_connection_handler(self, handler):
        self._connection_handler = handler

    def popup_connection_info(self):
        state = "not_configured"
        if self._debugging_port_file:
            from .popups import endpoint_from_file
            try:
                endpoint_from_file(str(self._debugging_port_file))
                state = "prepared"
            except (OSError, ValueError):
                state = "needs_setup"
        return {"state": state, "browser": self._popup_browser}

    def configure_popup_connection(self, browser):
        if self._task_selected:
            raise HandsError("policy_denied", "Termina o detén la tarea antes de cambiar la conexión.")
        from .configuration import save_configuration
        self._debugging_port_file = save_configuration(self._popup_configuration, browser)
        self._popup_browser = browser or "opera_gx"
        return self.popup_connection_info()

    async def connection_status(self):
        try:
            wire = await NativeWire.connect(self._connection_path, probe=True)
            await wire.close()
            return "connected"
        except HandsError:
            return "disconnected"

    async def _ensure_connected(self):
        if self._conn is not None and not self._conn.closed:
            return
        if self._task_selected:
            raise HandsError("browser_unavailable", "La pestaña se desconectó. Vuelve a conectarla y pide una nueva tarea.",
                             detail={"reason": "personal_browser_revoked"})
        self._reset_sessions()
        wire = await NativeWire.connect(self._connection_path)
        wire.policy = lambda: {"origins": sorted(self._allowed_origins), "loopback": self._allow_loopback}
        conn = CdpConnection(wire)
        self._conn = conn
        self._task_selected = True
        self._lost_reason = None
        conn.on_close(lambda: self._on_conn_closed(conn))
        conn.on_lost(lambda reason: self._on_conn_lost(conn, reason))
        conn.on("Target.attachedToTarget", self._on_attached)
        conn.on("Target.detachedFromTarget", self._on_detached)
        # El guardián de red corre dentro de la extensión: incluso si este
        # proceso pierde la conexión puede resolver solicitudes ya pausadas.
        conn.on("Manos.blocked", lambda p, _: self._record_blocked(str(p.get("origin", "")), str(p.get("method", ""))))
        conn.on("Page.javascriptDialogOpening", self._on_dialog)
        conn.on("Page.javascriptDialogClosed", self._on_dialog_closed)
        conn.on("Manos.popup", self._on_popup)
        conn.on("Manos.popupFailed", self._popup_failed)
        try:
            info = await conn.call("Manos.attach")
            for tab in info.get("tabs", [info]):
                await self._register_shared_tab(tab)
            self._current = str(info["tabId"])
            if self._debugging_port_file:
                await self._start_popups()
        except BaseException:
            await self.detach()
            raise

    async def _start_popups(self):
        operation = asyncio.create_task(self._require_conn().call("Manos.popupsStart", {
            "portFile": str(self._debugging_port_file)}, timeout_s=140))
        try:
            # Fast reuse stays invisible. A manual browser decision gets its
            # own waiting state without spending the action's work deadline.
            await asyncio.wait({operation}, timeout=.5)
            if not operation.done() and self._connection_handler is not None:
                await self._connection_handler(operation)
            await operation
        except HandsError:
            raise HandsError("browser_unavailable", "No se completó la conexión. Revisa el aviso de Opera y vuelve a pedir la tarea.",
                             detail={"reason": "popup_connection_unavailable"}) from None
        finally:
            if not operation.done():
                operation.cancel()
            await asyncio.gather(operation, return_exceptions=True)

    def _on_popup(self, tab, _sid):
        job = asyncio.create_task(self._register_popup(tab))
        self._popup_jobs.add(job)
        job.add_done_callback(self._popup_jobs.discard)

    async def _register_popup(self, tab):
        try:
            await self._register_shared_tab(tab)
        except Exception:
            self._popup_error = "popup_handoff_failed"

    def _popup_failed(self, params, _sid):
        self._popup_error = "popup_handoff_failed"
        if params.get("reason") == "popup_connection_lost":
            # No further input may run under a stale claim of supervision.
            self._popup_error = "popup_connection_unavailable"
            if self._conn:
                self._conn.abort()

    async def _ensure_page(self):
        return self._tab_session(None)[0]

    async def _register_shared_tab(self, tab):
        target_id, sid = str(tab["tabId"]), str(tab.get("sessionId", "selected"))
        if target_id in self._pages:
            return
        session = _Session(sid, target_id, "page", None, asyncio.get_running_loop().create_future())
        self._pages[target_id] = sid
        self._sessions[sid] = session
        # Subscribe before renderer setup: an immediate popup dialog can hold
        # Network/Runtime commands until the user answers it.
        await self._require_conn().call("Page.enable", session_id=sid)
        await self._require_conn().call("Network.setBypassServiceWorker", {"bypass": True}, session_id=sid)
        await self._setup_session(session, False, str(tab.get("url", "")))
        await self._ready_session(sid)

    async def _apply_visibility(self, target_id, visible):
        # Conectar no roba el foco ni cambia la ventana activa del usuario.
        return None

    async def _page_info(self, target_id):
        sid = self._tab_session(target_id)[1]
        _, loader, url = await self._main_frame(sid)
        info = await self._require_conn().call("Manos.info", session_id=sid)
        return PageInfo(tab_id=target_id, url=url, title=str(info.get("title", "")), nav_id=loader)

    async def tabs(self):
        async with self._reading():
            if self._popup_jobs:
                await asyncio.gather(*tuple(self._popup_jobs))
            if self._popup_error:
                raise HandsError("browser_unavailable", "No pude conectar la ventana que abrió la página.",
                                 detail={"reason": self._popup_error})
            return tuple([await self._page_info(tab) for tab in tuple(self._pages)])

    async def switch_tab(self, tab_id):
        page = await super().switch_tab(tab_id)
        await self._require_conn().call("Manos.selectTab", session_id=self._pages[tab_id])
        return page

    async def new_tab(self, url="about:blank"):
        from asuna.hands.cdp.browser import validate_navigation_url
        url = validate_navigation_url(url)
        async with self._op_lock():
            info = await self._require_conn().call("Manos.newTab")
            await self._register_shared_tab(info)
            if self._debugging_port_file:
                await self._start_popups()
            self._current = str(info["tabId"])
            self._refs.clear()
            page = await self._page_info(self._current)
        # navigate obtains its own lock. The new tab is already guarded.
        page = await self.navigate(url) if url != "about:blank" else page
        await self._require_conn().call("Manos.selectTab", session_id=self._pages[page.tab_id])
        return page

    async def close_tab(self, tab_id):
        async with self._op_lock():
            tab, sid = self._tab_session(tab_id)
            await self._require_conn().call("Manos.closeTab", session_id=sid)
            self._pages.pop(tab, None)
            self._sessions.pop(sid, None)
            self._refs.clear()
            if self._current == tab:
                self._current = next(iter(self._pages), None)
            return True

    def _on_conn_lost(self, conn, reason):
        if conn is self._conn:
            self._lost_reason = reason

    def _kill_owned_now(self, reason):
        # Incluso ante fallos heredados del guardián: jamás hay proceso propio.
        self._lost_reason = reason
        if self._conn is not None:
            self._conn.abort()
        return False

    async def detach(self):
        conn, self._conn = self._conn, None
        if conn is not None:
            with contextlib.suppress(Exception):
                await conn.call("Manos.release", timeout_s=2)
            await conn.close(timeout_s=2)
        for job in tuple(self._popup_jobs):
            job.cancel()
        if self._popup_jobs:
            await asyncio.gather(*tuple(self._popup_jobs), return_exceptions=True)
        self._popup_error = None
        self._reset_sessions()
        self._refs.clear()

    async def end_task(self):
        await self.detach()
        self._task_selected = False
        self.set_submit_policy(())

    async def close(self):
        self._gen += 1
        inner = self._ensure_inner
        if inner is not None and not inner.done():
            inner.cancel()
            with contextlib.suppress(BaseException):
                await inner
        await self.end_task()

    async def download(self, *, dest_dir, ref=None, url=None, timeout_s=120.0):
        if (ref is None) == (url is None) or not 1 <= timeout_s <= 3600:
            raise HandsError("invalid_args", "Elige un enlace o una URL y un plazo válido.")
        async with self._op_lock():
            conn = self._require_conn()
            href = await self._link_href(ref) if ref is not None else None
            if ref is not None and (not href or href.startswith(("blob:", "data:"))):
                from .capture import download_button_locked
                return await download_button_locked(self, ref, dest_dir, timeout_s)
            expected = validate_navigation_url(url if url is not None else href or "")
            if expected == "about:blank":
                raise HandsError("invalid_args", "Esa página no es descargable.")
            await asyncio.to_thread(prepare_download_directory, dest_dir)
            job = None
            stage = None
            try:
                job = await conn.call("Manos.downloadBegin", {"url": expected})
                deadline = asyncio.get_running_loop().time() + timeout_s
                while True:
                    status = await conn.call("Manos.downloadStatus", {"downloadId": job["downloadId"]})
                    if status.get("state") == "complete":
                        break
                    if status.get("state") == "interrupted":
                        raise HandsError("io_error", "El navegador interrumpió la descarga.", attempted=True)
                    if asyncio.get_running_loop().time() >= deadline:
                        raise HandsError("timeout", "La descarga no terminó a tiempo.", attempted=True)
                    await asyncio.sleep(0.2)
                # No scans of Downloads or history. Trust only the exact ID
                # created by the extension and its unique staging directory.
                source = Path(str(status.get("path", "")))
                token = str(job.get("token", ""))
                if (not re.fullmatch(r"[a-f0-9-]{36}", token) or status.get("token") != token
                        or source.parent.name != token or source.parent.parent.name != "staging"
                        or source.parent.parent.parent.name != "Shoko" or not source.is_absolute()
                        or source.is_symlink() or source.is_junction() or not source.is_file()
                        or any(p.is_symlink() or p.is_junction() for p in source.parents)
                        or status.get("url") != expected or not status.get("exists")):
                    raise HandsError("verification_failed", "La descarga no coincide con la solicitada.", attempted=True)
                final_url = validate_navigation_url(str(status.get("sourceUrl") or ""))
                name = unquote(urlsplit(final_url).path.rsplit("/", 1)[-1]) or "descarga"
                if not Path(name).suffix:
                    name += mimetypes.guess_extension(str(status.get("mime", ""))) or ""
                stage = await asyncio.to_thread(tempfile.mkdtemp, prefix=".shoko-descarga-", dir=dest_dir)
                staged = os.path.join(stage, "payload")
                # Copy permits a destination on another drive. The extension
                # removes only its own download after our local verification.
                await asyncio.to_thread(shutil.copyfile, source, staged)
                size, digest = await asyncio.to_thread(_hash_file, staged)
                if status.get("size", -1) >= 0 and status["size"] != size:
                    raise HandsError("verification_failed", "El tamaño descargado cambió.", attempted=True)
                final, renamed = await asyncio.to_thread(_move_download, staged, stage, dest_dir, name)
                return DownloadResult(final, size, digest, name, os.path.basename(final), renamed, final_url)
            finally:
                if job is not None:
                    with contextlib.suppress(Exception):
                        await conn.call("Manos.downloadDiscard", {"downloadId": job["downloadId"]}, timeout_s=3)
                if stage is not None:
                    await _remove_tree_bounded(stage)
