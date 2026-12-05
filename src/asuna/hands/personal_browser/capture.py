"""Button downloads: consume the response of the chosen frame's navigation.

The extension holds the response before Chrome saves it. No second HTTP
request, downloads-history scan or global browser download-directory change.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
from email.message import Message
import hashlib
import os
import tempfile
from urllib.parse import unquote, urlsplit

from asuna.hands.cdp.browser import (prepare_download_directory, validate_navigation_url,
    _hash_file, _move_download, _remove_tree_bounded)
from asuna.hands.models import HandsError
from asuna.hands.ports import DownloadResult

MAX_BYTES = 64 * 1024 * 1024


async def download_button_locked(browser, ref, dest_dir, timeout_s):
    conn = browser._require_conn()
    # Resolve the exact observed element before arming; _click_locked checks
    # it again immediately before input, including navigation and occlusion.
    resolved = await browser._revalidate(ref)
    sid, frame = resolved.session_id, resolved.frame_id
    browser._release(sid, resolved.group)
    await asyncio.to_thread(prepare_download_directory, dest_dir)
    job = stage = click = None
    attempted = False
    try:
        async with asyncio.timeout(timeout_s):
            job = await conn.call("Manos.captureBegin", {"frame": frame, "backend": resolved.ref.backend_id}, session_id=sid)
            attempted = True
            # Chromium may keep mouseReleased pending until the navigation
            # response resolves. Consume that response concurrently with input.
            click = asyncio.create_task(browser._click_locked(ref, observe_navigation=False))
            while True:
                if click.done():
                    click.result()
                status = await conn.call("Manos.captureStatus", job, session_id=sid)
                if status.get("error"):
                    reason = status["error"] if status["error"] in ("multiple_downloads", "download_too_large") else "download_not_file"
                    raise HandsError("verification_failed", "El botón no produjo una única descarga comprobable.",
                                     attempted=True, detail={"reason": reason})
                if status.get("ready"):
                    break
                await asyncio.sleep(.1)
            source_url = validate_navigation_url(status.get("url", ""))
            if source_url == "about:blank":
                raise HandsError("verification_failed", "No pude comprobar el origen de la descarga.", attempted=True)
            expected_size = status.get("expectedSize")
            if type(expected_size) is int and expected_size > MAX_BYTES:
                raise HandsError("unsupported", "La descarga del botón supera los 64 MiB.", attempted=True,
                                 detail={"reason": "download_too_large"})
            header = Message(); header["Content-Disposition"] = status.get("disposition", "")
            name = (status.get("filename") if status.get("generated") else header.get_filename()) or unquote(urlsplit(source_url).path.rsplit("/", 1)[-1]) or "descarga"
            stage = await asyncio.to_thread(tempfile.mkdtemp, prefix=".shoko-descarga-", dir=dest_dir)
            payload = os.path.join(stage, "payload")
            size, digest = 0, hashlib.sha256()
            with open(payload, "xb") as output:
                while True:
                    chunk = await conn.call("Manos.captureRead", job, session_id=sid, timeout_s=30)
                    if not isinstance(chunk.get("data"), str) or type(chunk.get("eof")) is not bool:
                        raise HandsError("verification_failed", "Respuesta de descarga incompleta.", attempted=True)
                    try:
                        data = base64.b64decode(chunk["data"], validate=True) if chunk.get("base64Encoded") else chunk["data"].encode("utf-8")
                    except (ValueError, UnicodeError):
                        raise HandsError("verification_failed", "Bytes de descarga inválidos.", attempted=True) from None
                    size += len(data)
                    if size > MAX_BYTES:
                        raise HandsError("unsupported", "La descarga del botón supera los 64 MiB.", attempted=True,
                                         detail={"reason": "download_too_large"})
                    digest.update(data)
                    output.write(data)
                    if chunk["eof"]:
                        break
            if expected_size is not None and (type(expected_size) is not int or expected_size != size):
                raise HandsError("verification_failed", "El archivo recibido está incompleto.", attempted=True,
                                 detail={"reason": "download_incomplete"})
            if status.get("sha256") and status["sha256"] != digest.hexdigest():
                raise HandsError("verification_failed", "Los bytes recibidos no coinciden con el archivo generado por la página.", attempted=True)
            await conn.call("Manos.captureDiscard", job, session_id=sid, timeout_s=3)
            job = None
            await click
            # Check the completed file independently of the transport/stream.
            checked_size, checked_digest = await asyncio.to_thread(_hash_file, payload)
            if (checked_size, checked_digest) != (size, digest.hexdigest()):
                raise HandsError("verification_failed", "El archivo guardado no coincide con la descarga.", attempted=True)
            final, renamed = await asyncio.to_thread(_move_download, payload, stage, dest_dir, name)
            return DownloadResult(final, size, checked_digest, name, os.path.basename(final), renamed, source_url)
    except TimeoutError:
        raise HandsError("timeout", "El botón no produjo una descarga completa dentro del plazo.", attempted=attempted,
                         detail={"reason": "download_not_file"}) from None
    finally:
        if job:
            with contextlib.suppress(Exception):
                await conn.call("Manos.captureDiscard", job, session_id=sid, timeout_s=3)
        if click:
            if not click.done():
                click.cancel()
            with contextlib.suppress(BaseException):
                await click
        if stage:
            await _remove_tree_bounded(stage)
