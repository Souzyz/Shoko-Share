"""Controles semánticos acotados de Spotify sobre el puerto de escritorio.

Nunca expone clics arbitrarios, cuenta, favoritos, compartir ni compras. Cada
acción vuelve a localizar el control en una instantánea de la misma ventana.
"""
from __future__ import annotations

import asyncio
import hashlib
import re
import time
from dataclasses import dataclass
from urllib.parse import unquote, urlsplit

from asuna.hands.catalog import normalize
from asuna.hands.context import same_window
from asuna.hands.models import HandsError, UiElement, UiSnapshot, WindowInfo
from asuna.hands.ports import DesktopPort

_SEARCH = frozenset({"what do you want to play?", "que quieres reproducir?", "buscar", "search"})
_BAR = frozenset({"now playing bar", "barra de reproduccion", "barra de reproduccion actual"})
_CONTROLS = frozenset({"player controls", "controles del reproductor", "controles de reproduccion"})
_RESULTS = frozenset({"search results", "resultados de busqueda", "resultados de la busqueda"})
_PLAY = frozenset({"play", "reproducir"})
_PAUSE = frozenset({"pause", "pausar", "pausa"})


def norm(value: str) -> str:
    return normalize(value).replace("¿", "").strip()


def descendants(snapshot: UiSnapshot, root: UiElement) -> tuple[UiElement, ...]:
    included = {root.ref}
    result = []
    for element in snapshot.elements:
        if element.parent in included:
            included.add(element.ref)
            result.append(element)
    return tuple(result)


def unique(items, description: str):
    selected = list(items)
    if len(selected) != 1:
        raise HandsError("not_found", f"No identifiqué un único control de {description} en Spotify.")
    return selected[0]


@dataclass(frozen=True, repr=False)
class Track:
    title: str
    artist: str
    key: str
    button: UiElement


@dataclass(frozen=True, repr=False)
class Search:
    query: str
    tracks: tuple[Track, ...]


def search_field(snapshot: UiSnapshot) -> UiElement:
    return unique((e for e in snapshot.elements if e.role in ("edit", "combobox") and e.enabled
                   and not e.is_password and norm(e.name) in _SEARCH and "value" in e.patterns), "búsqueda")


def tracks_in(snapshot: UiSnapshot) -> tuple[Track, ...]:
    groups = [e for e in snapshot.elements if e.role in ("datagrid", "table", "list")
              and norm(e.name) in _RESULTS and not e.offscreen]
    if len(groups) != 1:
        return ()
    children = descendants(snapshot, groups[0])
    rows = [e for e in children if e.role in ("dataitem", "listitem") and e.parent == groups[0].ref]
    tracks = []
    seen = set()
    for row in rows:
        elements = descendants(snapshot, row)
        by = next((e.name.split("•", 1)[1].strip() for e in elements
                   if re.match(r"^(?:Song|Canción|Cancion)\s*•", e.name, re.I)), "")
        title = row.name.strip()
        link = next((e.value for e in elements if e.role == "hyperlink" and e.value
                     and urlsplit(e.value).hostname == "xpui.app.spotify.com"
                     and re.fullmatch(r"/track/[A-Za-z0-9]{22}", urlsplit(e.value).path)), None)
        buttons = [e for e in elements if e.role == "button" and e.enabled and not e.is_password
                   and (norm(e.name) in _PLAY or norm(e.name).startswith(("play ", "reproducir ")))]
        if not title or not by or not link or len(buttons) != 1:
            continue
        key = hashlib.sha256(link.encode()).hexdigest()
        if key in seen:
            # Una misma URI repetida no identifica una fila única.
            tracks = [t for t in tracks if t.key != key]
            continue
        seen.add(key)
        tracks.append(Track(title, by, key, buttons[0]))
    return tuple(tracks[:5])


def query_link(value: str | None, query: str) -> bool:
    if not value:
        return False
    url = urlsplit(value)
    return (url.scheme == "https" and url.hostname == "xpui.app.spotify.com"
            and url.path.startswith("/search/")
            and unquote(url.path[len("/search/"):].split("/", 1)[0]).casefold() == query.casefold())


def query_visible(snapshot: UiSnapshot, query: str) -> bool:
    # El valor del campo por sí solo puede convivir con resultados antiguos.
    # La navegación de búsqueda expuesta por Spotify debe coincidir también.
    for e in snapshot.elements:
        if e.role != "hyperlink" or not e.value or e.offscreen:
            continue
        if query_link(e.value, query):
            return True
    return False


def playback(snapshot: UiSnapshot) -> dict:
    bars = [e for e in snapshot.elements if norm(e.name) in _BAR]
    bar = unique(bars, "reproducción")
    children = descendants(snapshot, bar)
    controls = unique((e for e in children if norm(e.name) in _CONTROLS), "reproducción")
    buttons = descendants(snapshot, controls)
    play = [e for e in buttons if e.role == "button" and e.enabled and norm(e.name) in _PLAY]
    pause = [e for e in buttons if e.role == "button" and e.enabled and norm(e.name) in _PAUSE]
    state = "playing" if len(pause) == 1 and not play else "paused" if len(play) == 1 and not pause else "unknown"
    links = [e.name for e in children if e.role == "hyperlink" and e.name]
    position = next((e.name for e in children if e.role == "text" and re.fullmatch(r"\d{1,3}:\d{2}(?::\d{2})?", e.name)), None)
    seconds = None
    if position is not None:
        seconds = 0
        for component in position.split(":"):
            seconds = seconds * 60 + int(component)
    return {"state": state, "title": links[0] if links else "", "artist": ", ".join(links[1:5]),
            "position_s": seconds, "button": (pause or play)[0] if state != "unknown" else None}


class SpotifyController:
    def __init__(self, desktop: DesktopPort, *, settle_s: float = 12, poll_s: float = 0.35):
        self.desktop = desktop
        self.settle_s = settle_s
        self.poll_s = poll_s

    async def _fresh(self, window: WindowInfo) -> WindowInfo:
        current = await self.desktop.window_info(window.hwnd)
        if not same_window(window, current) or current.effective_process.casefold() != "spotify.exe" \
                or current.protected or not current.visible:
            raise HandsError("target_changed", "La ventana elegida ya no es Spotify.")
        return current

    async def snapshot(self, window: WindowInfo, *, full=False) -> UiSnapshot:
        await self._fresh(window)
        snapshot = await self.desktop.snapshot(window.hwnd, window.pid, max_nodes=5000 if full else 500, max_depth=32)
        await self._fresh(window)
        return snapshot

    async def status(self, window: WindowInfo) -> dict:
        return await self._read_ready(window, playback)

    async def _read_ready(self, window: WindowInfo, read):
        """Loading or a bounded tree can temporarily hide the player.

        Recover with fresh reads only. No search, toggle or click is replayed.
        Identity changes and policy errors still stop immediately.
        """
        deadline = time.monotonic() + self.settle_s
        while True:
            snapshot = await self.snapshot(window)
            try:
                try:
                    return read(snapshot)
                except HandsError as error:
                    if error.code != "not_found" or not snapshot.truncated:
                        raise
                    return read(await self.snapshot(window, full=True))
            except HandsError as error:
                if error.code != "not_found" or time.monotonic() >= deadline:
                    raise
            await asyncio.sleep(self.poll_s)

    async def search(self, window: WindowInfo, query: str) -> Search:
        field = await self._read_ready(window, search_field)
        await self._fresh(window)
        await self.desktop.set_value(field.ref, query, hwnd=window.hwnd, expect_pid=window.pid)
        try:
            return await self._search_results(window, query)
        except HandsError as error:
            error.attempted = True
            raise

    async def _search_results(self, window: WindowInfo, query: str) -> Search:
        value_deadline = time.monotonic() + self.settle_s
        while True:
            field = await self._read_ready(window, search_field)
            if (field.value or "").casefold() == query.casefold():
                break
            if time.monotonic() >= value_deadline:
                raise HandsError("verification_failed", "La búsqueda no quedó escrita en Spotify.", attempted=True)
            await asyncio.sleep(self.poll_s)
        # Algunas versiones CEF anuncian el foco en una barra interna aunque
        # el buscador esté activo. Elegir la sugerencia exacta evita teclas.
        submit_deadline = time.monotonic() + self.settle_s
        while True:
            snapshot = await self.snapshot(window, full=True)
            if (search_field(snapshot).value or "").casefold() != query.casefold():
                raise HandsError("target_changed", "La búsqueda cambió mientras esperaba.", attempted=True)
            dropdowns = [e for e in snapshot.elements if e.automation_id == "search-dropdown" and not e.offscreen]
            suggestions = [e for root in dropdowns for e in descendants(snapshot, root)
                           if e.role in ("dataitem", "listitem") and norm(e.name) == norm(query)
                           and e.enabled and not e.offscreen]
            # Chromium expone tanto la fila como su celda con el mismo nombre.
            nested = {e.ref for root in suggestions for e in descendants(snapshot, root)}
            suggestions = [e for e in suggestions if e.ref not in nested]
            if len(suggestions) == 1:
                suggestion = suggestions[0]
                link = unique((e for e in descendants(snapshot, suggestion)
                               if e.role == "hyperlink" and e.enabled and not e.offscreen
                               and norm(e.name) == norm(query) and query_link(e.value, query)
                               and "invoke" in e.patterns), "la búsqueda elegida")
                await self._invoke(window, link)
                break
            if time.monotonic() >= submit_deadline:
                raise HandsError("verification_failed", "No identifiqué la sugerencia exacta de búsqueda.", attempted=True)
            await asyncio.sleep(self.poll_s)
        deadline = time.monotonic() + self.settle_s
        while True:
            snapshot = await self.snapshot(window, full=True)
            if (search_field(snapshot).value or "").casefold() != query.casefold():
                raise HandsError("target_changed", "La búsqueda cambió mientras esperaba.", attempted=True)
            tracks = tracks_in(snapshot)
            if tracks and query_visible(snapshot, query):
                return Search(query, tracks)
            if query_visible(snapshot, query) and any(re.search(r"^(?:No results found|No se han encontrado resultados|No se encontraron resultados)",
                             e.name, re.I) for e in snapshot.elements if not e.offscreen):
                return Search(query, ())
            if time.monotonic() >= deadline:
                raise HandsError("verification_failed", "No pude comprobar resultados para esa búsqueda.", attempted=True)
            await asyncio.sleep(self.poll_s)

    async def _invoke(self, window: WindowInfo, button: UiElement) -> None:
        await self._fresh(window)
        fresh = await self.desktop.element(button.ref, hwnd=window.hwnd, expect_pid=window.pid)
        if (fresh.role, fresh.name, fresh.automation_id, fresh.parent, fresh.value) != (
                button.role, button.name, button.automation_id, button.parent, button.value) or not fresh.enabled or fresh.is_password:
            raise HandsError("target_changed", "El control de reproducción cambió.")
        if "invoke" in fresh.patterns:
            await self.desktop.invoke(fresh.ref, hwnd=window.hwnd, expect_pid=window.pid)
        else:
            await self.desktop.click(window.hwnd, window.pid, ref=fresh.ref)

    async def set_playback(self, window: WindowInfo, *, playing: bool, search: Search | None = None,
                           index: int | None = None) -> dict:
        desired = "playing" if playing else "paused"
        expected = None
        attempted = False
        if index is not None:
            if not playing or search is None or not 1 <= index <= len(search.tracks):
                raise HandsError("invalid_args", "Ese resultado no pertenece a la búsqueda de esta tarea.")
            expected = search.tracks[index - 1]
            snapshot = await self.snapshot(window, full=True)
            if (search_field(snapshot).value or "").casefold() != search.query.casefold() or not query_visible(snapshot, search.query):
                raise HandsError("target_changed", "La búsqueda cambió; no reproduje otra canción.")
            track = unique((t for t in tracks_in(snapshot) if t.key == expected.key), "la canción elegida")
            await self._invoke(window, track.button)
            attempted = True
        else:
            initial = await self.status(window)
            if initial["state"] == "unknown":
                raise HandsError("not_found", "No identifiqué el estado del reproductor de Spotify.")
            if initial["state"] != desired:
                await self._invoke(window, initial["button"])
                attempted = True
        try:
            return await self._verify_playback(window, playing=playing, expected=expected)
        except HandsError as error:
            error.attempted = error.attempted or attempted
            raise

    async def _verify_playback(self, window: WindowInfo, *, playing: bool, expected: Track | None) -> dict:
        desired = "playing" if playing else "paused"
        deadline = time.monotonic() + self.settle_s
        first = None
        while True:
            status = await self.status(window)
            matches = expected is None or (norm(status["title"]) == norm(expected.title)
                        and all(norm(a.strip()) in norm(status["artist"]) for a in expected.artist.split(",")))
            if status["state"] == desired and status["title"] and matches:
                if not playing:
                    return status
                if first and first["title"] == status["title"] and isinstance(first["position_s"], int) \
                        and isinstance(status["position_s"], int) and status["position_s"] > first["position_s"]:
                    return status
                first = status if first is None or first["title"] != status["title"] else first
            else:
                first = None
            if time.monotonic() >= deadline:
                raise HandsError("verification_failed", "No pude comprobar la reproducción solicitada.")
            await asyncio.sleep(self.poll_s)
