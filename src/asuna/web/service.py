"""Bounded public research; no-key default with an explicitly selected Tavily adapter."""
import asyncio
from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import ssl
from collections.abc import Callable
from typing import Literal

import httpx

from asuna.config.web import WebSettings
from asuna.web.models import Source, WebIntent, WebResult, public_url

Progress = Callable[[Literal["searching", "reading", "answering"]], None]


def progress(callback: Progress | None, phase: Literal["searching", "reading", "answering"]) -> None:
    if callback is not None:
        try:
            callback(phase)
        except Exception:
            pass  # optional UI must never turn a lookup into a failed request


_ERRORS = {
    "unconfigured": "El proveedor seleccionado necesita la clave de Tavily; la búsqueda pública no requiere clave.",
    "disabled": "La búsqueda web está desactivada en la configuración.",
    "invalid": "Necesito una búsqueda de hasta 500 caracteres o hasta tres enlaces públicos, sin credenciales.",
    "budget": "Se alcanzó el límite mensual de consultas web de Shoko.",
    "budget_unavailable": "No pude comprobar el límite de consultas web. Inténtalo más tarde.",
    "authentication": "Tavily rechazó la clave de búsqueda. Hay que revisarla en la configuración.",
    "rate_limit": "El sitio limitó la consulta o pidió verificación. No pude continuar; inténtalo más tarde.",
    "timeout": "La consulta web tardó demasiado. No pude completar la lectura; puedes intentarlo otra vez.",
    "unavailable": "No pude conectar con la búsqueda web. Puedes intentarlo más tarde.",
    "invalid_response": "La búsqueda devolvió una respuesta que no pude leer.",
    "empty": "No encontré fuentes utilizables para esa búsqueda. Prueba con otros términos.",
    "unreadable": "No pude leer ese enlace. Puedes pegar aquí el fragmento que quieres revisar.",
    "context": "No hay espacio suficiente para las fuentes en esta consulta. Prueba con una pregunta más corta.",
}


class WebError(Exception):
    def __init__(self, code: str):
        self.code = code if code in _ERRORS else "unavailable"
        super().__init__(self.code)

    @property
    def user_message(self) -> str:
        return _ERRORS[self.code]


class WebAllowance:
    """Conservative count of HTTP attempts, never a bill or provider credit count."""
    def __init__(self, path: Path, limit: int):
        self.path, self.limit = path, limit

    def reserve(self, *, now: datetime | None = None) -> None:
        month = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(self.path, timeout=.2)) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("CREATE TABLE IF NOT EXISTS web_allowance (month TEXT PRIMARY KEY, requests INTEGER NOT NULL CHECK(requests >= 0))")
                row = conn.execute("SELECT requests FROM web_allowance WHERE month=?", (month,)).fetchone()
                used = row[0] if row else 0
                if type(used) is not int or used < 0 or used >= self.limit:
                    raise WebError("budget")
                conn.execute("INSERT INTO web_allowance(month, requests) VALUES(?,?) ON CONFLICT(month) DO UPDATE SET requests=excluded.requests", (month, used + 1))
        except (OSError, sqlite3.Error):
            raise WebError("budget_unavailable") from None


class WebService:
    def __init__(self, settings: WebSettings, allowance: WebAllowance, *, transport=None):
        self.settings, self.allowance, self._transport = settings, allowance, transport

    @property
    def available(self) -> bool:
        return self.settings.configured

    async def lookup(self, intent: WebIntent, on_progress: Progress | None = None) -> WebResult:
        if not self.available:
            raise WebError("unconfigured" if self.settings.enabled else "disabled")
        if (bool(intent.query) == bool(intent.urls) or len(intent.query) > 500 or
                len(intent.urls) > self.settings.max_sources):
            raise WebError("invalid")
        urls = tuple(public_url(url) for url in intent.urls)
        if any(url is None for url in urls):
            raise WebError("invalid")
        try:
            async with asyncio.timeout(self.settings.timeout_s):
                if self.settings.provider == "public":
                    from asuna.web.public import public_lookup
                    return await public_lookup(self.settings, self.allowance, intent.query, urls,
                                               on_progress, transport=self._transport)
                # One per-turn client, closed on every exit/cancel; no startup I/O.
                async with httpx.AsyncClient(transport=self._transport, trust_env=False,
                        verify=ssl.create_default_context(),
                        follow_redirects=False, timeout=httpx.Timeout(self.settings.timeout_s, connect=5)) as client:
                    return await self._lookup(client, intent.query, urls, on_progress)
        except (TimeoutError, httpx.TimeoutException):
            raise WebError("timeout") from None
        except httpx.HTTPError:
            raise WebError("unavailable") from None

    async def _post(self, client: httpx.AsyncClient, endpoint: str, payload: dict) -> dict:
        self.allowance.reserve()  # cancellation/uncertainty never refunds an attempt
        key = self.settings.tavily_api_key.get_secret_value()
        async with client.stream("POST", f"https://api.tavily.com/{endpoint}",
                headers={"Authorization": f"Bearer {key}"}, json=payload) as response:
            if response.status_code in (401, 403):
                raise WebError("authentication")
            if response.status_code in (429, 432, 433):
                raise WebError("rate_limit")
            if response.status_code != 200:
                raise WebError("unavailable")
            raw = bytearray()
            async for chunk in response.aiter_bytes(16384):
                if len(raw) + len(chunk) > 1_000_000:
                    raise WebError("invalid_response")
                raw.extend(chunk)
        try:
            data = json.loads(raw)
        except (ValueError, UnicodeError, RecursionError):
            raise WebError("invalid_response") from None
        if not isinstance(data, dict) or not isinstance(data.get("results"), list):
            raise WebError("invalid_response")
        return data

    async def _lookup(self, client, query, urls, callback) -> WebResult:
        sources: list[Source] = []
        if query:
            progress(callback, "searching")
            data = await self._post(client, "search", {"query": query, "search_depth": "basic",
                "max_results": self.settings.max_sources, "topic": "general", "include_answer": False,
                "include_raw_content": False, "include_images": False, "auto_parameters": False})
            for row in data["results"][:10]:
                if not isinstance(row, dict):
                    continue
                url = public_url(row.get("url"))
                if url is None or any(s.url == url for s in sources):
                    continue
                title = row.get("title") if isinstance(row.get("title"), str) else url
                content = row.get("content") if isinstance(row.get("content"), str) else ""
                sources.append(Source(" ".join(title.split())[:100], url, content[:1800]))
                if len(sources) == self.settings.max_sources:
                    break
            if not sources:
                raise WebError("empty")
        else:
            sources = [Source(url, url, "") for url in urls]
        progress(callback, "reading")
        try:
            payload = {"urls": [s.url for s in sources], "extract_depth": "basic",
                "include_images": False, "format": "text", "timeout": 10}
            if query:
                payload.update(query=query, chunks_per_source=3)
            data = await self._post(client, "extract", payload)
            extracted = {}
            for row in data["results"][:20]:
                if isinstance(row, dict) and isinstance(row.get("raw_content"), str) and row["raw_content"].strip():
                    extracted[public_url(row.get("url"))] = row["raw_content"][:1800]
            sources = [Source(s.title, s.url, extracted.get(s.url, s.content), s.url in extracted) for s in sources]
        except WebError:
            if not query:
                raise
            # Search snippets remain usable but are explicitly labeled as such.
        unreadable = sum(not s.content.strip() for s in sources) if not query else 0
        sources = [s for s in sources if s.content.strip()]
        if not sources:
            raise WebError("empty" if query else "unreadable")
        progress(callback, "answering")
        return WebResult(tuple(sources), datetime.now(timezone.utc).isoformat(), unreadable_count=unreadable)
