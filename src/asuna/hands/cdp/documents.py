"""Read a fresh bounded copy of the PDF selected by the current browser page.

The request happens in the tab's isolated world: no cookie export, Python HTTP
client or arbitrary model-provided URL. The bytes are ephemeral and use the
same local PDF extraction worker as chosen files.
"""
from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import uuid
from urllib.parse import urlsplit

from asuna.hands.file_observation import describe_bytes
from asuna.hands.models import HandsError

MAX_BYTES = 16 * 1024 * 1024
CHUNK_BYTES = 96 * 1024

DETECT_PDF = r"""(() => {
  if (document.contentType === 'application/pdf') return {urls:[location.href]};
  const urls=[];
  for (const el of document.querySelectorAll('embed[type="application/pdf"],object[type="application/pdf"],iframe')) {
    const raw=el.getAttribute(el.localName==='object'?'data':'src');
    if (!raw) continue;
    try {
      const u=new URL(raw,document.baseURI);
      if (el.localName==='iframe' && !u.pathname.toLowerCase().endsWith('.pdf')) continue;
      if (!urls.includes(u.href)) urls.push(u.href);
    } catch {}
  }
  return {urls:urls.slice(0,3)};
})()"""

FETCH_PDF = r"""(async () => {
  const controller=new AbortController(), timer=setTimeout(()=>controller.abort(),25000);
  let reader;
  try {
    const response=await fetch(%s,{method:'GET',credentials:'same-origin',redirect:'error',cache:'no-store',signal:controller.signal});
    if (!response.ok || !response.body) return {error:'http'};
    const advertised=Number(response.headers.get('content-length')||0);
    if (advertised>%d) return {error:'too_large'};
    reader=response.body.getReader(); let length=0; const chunks=[];
    while (true) {
      const item=await reader.read(); if (item.done) break;
      length+=item.value.length; if (length>%d) return {error:'too_large'};
      chunks.push(item.value);
    }
    const bytes=new Uint8Array(length); let offset=0;
    for (const chunk of chunks) {bytes.set(chunk,offset);offset+=chunk.length;}
    return {bytes,length,mime:response.headers.get('content-type')||''};
  } catch { return {error:'fetch'}; }
  finally {clearTimeout(timer);controller.abort();if(reader)try{await reader.cancel();}catch{}}
})()"""


def selected_url(detection, page_url):
    candidates = detection.get("urls") if isinstance(detection, dict) else None
    if not isinstance(candidates, list) or len(candidates) != 1 or not isinstance(candidates[0], str):
        reason = "document_ambiguous" if isinstance(candidates, list) and len(candidates) > 1 else "document_missing"
        raise HandsError("unsupported", "No hay un PDF único en esta pestaña; abre el documento que quieres leer.",
                         detail={"reason": reason})
    url = candidates[0]
    try:
        parsed, page = urlsplit(url), urlsplit(page_url)
        if len(url) > 2000 or parsed.username or parsed.password or any(ord(c) < 32 for c in url):
            raise ValueError()
        if parsed.scheme == "blob":
            embedded = urlsplit(parsed.path)
            if (embedded.scheme, embedded.netloc) != (page.scheme, page.netloc):
                raise ValueError()
        elif parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError()
        return url
    except ValueError:
        raise HandsError("policy_denied", "La dirección del documento no pertenece a una página web admitida.") from None


async def read_locked(browser, *, page_number=None):
    target, sid = await browser._page(None)
    frame, loader, page_url = await browser._main_frame(sid)
    context = await browser._world(sid, frame, loader)
    detection = (await browser._eval(sid, context, DETECT_PDF)).get("value")
    url = selected_url(detection, page_url)
    conn = browser._require_conn()
    group = "shoko-document-" + uuid.uuid4().hex
    try:
        result = await conn.call("Runtime.evaluate", {
            "expression": FETCH_PDF % (json.dumps(url), MAX_BYTES, MAX_BYTES), "contextId": context,
            "returnByValue": False, "awaitPromise": True, "silent": True, "objectGroup": group},
            session_id=sid, timeout_s=30)
        obj = (result.get("result") or {}).get("objectId")
        if result.get("exceptionDetails") or not obj:
            raise HandsError("unsupported", "No pude obtener una copia del PDF desde esta pestaña.")
        metadata = await browser._call_fn(sid, obj, "function(){return {error:this.error||'',length:this.length||0};}")
        if not isinstance(metadata, dict) or metadata.get("error"):
            reason = metadata.get("error") if isinstance(metadata, dict) else "fetch"
            raise HandsError("unsupported", "El documento supera los 16 MiB admitidos." if reason == "too_large" else
                             "No pude leer el PDF desde la sesión de esta pestaña; puede requerir abrirlo directamente.",
                             detail={"reason": "document_too_large" if reason == "too_large" else "document_fetch"})
        length = metadata.get("length")
        if type(length) is not int or not 1 <= length <= MAX_BYTES:
            raise HandsError("unsupported", "El tamaño del documento no es válido.")
        data = bytearray()
        for offset in range(0, length, CHUNK_BYTES):
            value = await browser._call_fn(sid, obj, """function(offset,size){
                const b=this.bytes.subarray(offset,offset+size);let text='';
                for(let i=0;i<b.length;i++)text+=String.fromCharCode(b[i]);return btoa(text);
            }""", offset, CHUNK_BYTES)
            try:
                chunk = base64.b64decode(value, validate=True)
            except (ValueError, TypeError):
                raise HandsError("verification_failed", "No pude comprobar los bytes del documento.") from None
            if len(chunk) != min(CHUNK_BYTES, length - offset):
                raise HandsError("verification_failed", "El documento se recibió incompleto.")
            data.extend(chunk)
        if b"%PDF-" not in data[:1024]:
            raise HandsError("unsupported", "La página devolvió un contenido distinto del PDF solicitado.",
                             detail={"reason": "document_not_pdf"})
        if await browser._main_frame(sid) != (frame, loader, page_url):
            raise HandsError("navigation_changed", "La pestaña cambió durante la lectura del documento.")
        after = (await browser._eval(sid, context, DETECT_PDF)).get("value")
        if selected_url(after, page_url) != url:
            raise HandsError("target_changed", "El documento mostrado cambió mientras lo leía.")
    finally:
        with contextlib.suppress(HandsError):
            await conn.call("Runtime.releaseObjectGroup", {"objectGroup": group}, session_id=sid, timeout_s=3)
    digest = hashlib.sha256(data).hexdigest()
    extracted = await describe_bytes(bytes(data), digest, "documento.pdf", None, page=page_number)
    if await browser._main_frame(sid) != (frame, loader, page_url):
        raise HandsError("navigation_changed", "La pestaña cambió durante la extracción del PDF.")
    final = (await browser._eval(sid, context, DETECT_PDF)).get("value")
    if selected_url(final, page_url) != url:
        raise HandsError("target_changed", "El documento mostrado cambió durante la extracción del PDF.")
    return {**extracted, "sha256": digest, "size": len(data), "source_url": url,
            "source": "fresh_browser_copy", "selected_page": page_number}
