"""Un aparato con esta misma base que copia a la Raspberry, como la PC.

Tiene su propia copia de todo, así que Shoko funciona sin conexión. Cada vuelta:
primero trae lo que cambió allá, después manda lo que cambió aquí. De cada cosa se
recuerda cómo quedó la última vez que las dos coincidieron (la base): con eso se
sabe quién la cambió, y si fueron los dos, se juntan.

Es la misma regla que sigue la app del iPhone y la Mac (`HomeSession` en Swift).
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import datetime

import httpx

from asuna.core.memory.canonicalize import canonicalize
from asuna.shared_memory.models import (
    MAX_BATCH, Fact, FileRef, Kind, RefusedError, SharedMemoryError, SharedThing, clean_id, outer_id,
)
from asuna.shared_memory.store import SharedStore
from asuna.storage.repos.shared_memory import PeerState
from asuna.storage.timefmt import utc_now

logger = logging.getLogger(__name__)

BASE = "/v1/memoria"
# Cuánto se junta antes de mandar: una respuesta perdida cuesta poco.
_PUSH_CHARS = 2 << 20
_THERE = "raspberry"


class PeerError(SharedMemoryError):
    """La Raspberry no contestó, o dijo que no. El texto se puede enseñar."""


@dataclass
class Tally:
    """Qué pasó en una vuelta. Solo cuentas."""

    brought: int = 0
    sent: int = 0
    merged: int = 0
    forgotten: int = 0
    files: int = 0
    # No se pudieron pasar esta vez; se intenta en la siguiente.
    waiting: int = 0
    kinds: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class Rehearsal:
    """Lo que daría juntar los recuerdos. Solo cuentas."""

    # Solo están aquí: se mandan.
    new: int
    # Dicen lo mismo que uno de allá: queda el más viejo.
    same: int
    # Ya están en los dos lados, con el mismo id.
    both: int
    # Se olvidaron allá: se olvidan aquí.
    forgotten: int
    # Solo están allá: llegan.
    theirs: int


class Peer:
    def __init__(
        self, store: SharedStore, http: httpx.AsyncClient, *,
        memories: Callable[[], Awaitable[dict[str, str]]], clock: Callable[[], datetime] = utc_now,
    ) -> None:
        """`http` ya trae la dirección de la Raspberry y la clave de este aparato.
        `memories` dice los recuerdos de aquí, por id y en su forma canónica."""
        self._store = store
        self._http = http
        self._memories = memories
        self._clock = clock
        # Lo que la Raspberry entiende; lo demás espera a que se actualice.
        self._kinds: frozenset[str] = frozenset()

    async def sync(self) -> Tally:
        """Una vuelta completa. Se puede cortar en cualquier punto y repetir."""
        tally = Tally()
        await self._store.refresh()
        here = await self._store.repo.peer_state(self._store.owner)
        there = await self._ask("GET", "/estado")
        if here is None or here.epoch != there["epoch"]:
            # La primera vez, o allá se restauró un respaldo: se compara todo.
            await self._store.repo.clear_bases(self._store.owner)
            here = PeerState(there["epoch"])
            await self._save(here)
        self._kinds = frozenset(there["kinds"])
        here = await self._bring(here, tally)
        await self._store.refresh()
        here = await self._tell_gone(here, tally)
        await self._send(here, tally)
        # Lo mandado regresa con su número; se da por visto aquí mismo.
        here = await self._bring(here, tally)
        await self._bring_files(tally)
        await self._save(replace(here, caught_up_at=self._clock()))
        return tally

    async def rehearse(self) -> Rehearsal:
        """Qué pasaría con los recuerdos de aquí si se juntaran con los de allá.
        No escribe nada, ni aquí ni allá."""
        there: dict[str, str] = {}
        gone: set[str] = set()
        cursor, more = 0, True
        while more:
            page = await self._ask("GET", "/cambios", params={"desde": cursor})
            for value in page["things"]:
                if value["kind"] == Kind.FACT.value:
                    text = Fact.read(value["body"]).text
                    there[clean_id(Kind.FACT, value["id"])] = canonicalize(text or "")
            gone |= {clean_id(Kind.FACT, value["id"]) for value in page["gone"]}
            cursor, more = page["next"], page["more"]
        here = await self._memories()
        texts = {text for each, text in there.items() if each not in here}
        fresh = {each: text for each, text in here.items() if each not in there and each not in gone}
        same = sum(text in texts for text in fresh.values())
        return Rehearsal(
            new=len(fresh) - same, same=same, both=len(here.keys() & there.keys()),
            forgotten=len(here.keys() & gone), theirs=len(there.keys() - here.keys()) - same)

    async def follow(self, seconds: float = 25) -> None:
        """Espera a que algo cambie allá, sin preguntar a cada rato."""
        here = await self._store.repo.peer_state(self._store.owner)
        if here is not None:
            await self._ask("GET", "/cambios", params={
                "desde": here.cursor, "limite": 1, "espera": int(seconds)}, timeout=seconds + 15)

    async def _save(self, state: PeerState) -> None:
        await self._store.repo.save_peer_state(self._store.owner, state)

    # --- Traer ---------------------------------------------------------------

    async def _bring(self, here: PeerState, tally: Tally) -> PeerState:
        more = True
        while more:
            page = await self._ask("GET", "/cambios", params={"desde": here.cursor})
            if page["epoch"] != here.epoch:
                raise PeerError("La Raspberry cambió a medio camino. Vuelve a intentarlo.")
            bases = await self._store.repo.bases(self._store.owner)
            for value in page["things"]:
                await self._take(_thing(value), bases, tally)
            ids = [gone["id"] for gone in page["gone"]]
            new = [one for one in ids if not await self._is_gone(one)]
            if new:
                await self._store.forget(new, _THERE)
                tally.forgotten += len(new)
            here = replace(here, cursor=page["next"])
            await self._save(here)
            more = page["more"]
        return here

    async def _is_gone(self, raw: str) -> bool:
        return await self._store.repo.is_gone(self._store.owner, clean_id(Kind.FACT, raw))

    async def _take(
        self, arrived: SharedThing | None, bases: dict[bytes, tuple[int, bytes]], tally: Tally
    ) -> None:
        if arrived is None:
            return  # De una Shoko más nueva: llegará cuando esta se actualice.
        key = self._store.key(arrived.kind, clean_id(arrived.kind, arrived.id))
        base = bases.get(key)
        if base is not None and base[0] == arrived.rev:
            return
        print_there = self._store.print_of(arrived.body)
        mine = await self._store.get(arrived.kind, arrived.id)
        keeps = arrived
        if mine is not None and mine.print != print_there and (
                base is None or base[1] != mine.print):
            keeps = replace(arrived, body=merge(arrived.kind, mine.body, arrived.body))
            tally.merged += 1
        elif mine is None or mine.print != print_there:
            tally.brought += 1
            tally.kinds[arrived.kind.value] = tally.kinds.get(arrived.kind.value, 0) + 1
        # El archivo puede tardar más que la cosa: se apunta y se baja después.
        if keeps.file is not None and await self._store.has_file(keeps.file.sha256) is None:
            await self._store.repo.expect_file(
                self._store.owner, self._store.file_key(keeps.file.sha256), keeps.file.size,
                self._clock())
        [outcome] = await self._store.put(
            [(keeps, 0 if mine is None else mine.rev)], _THERE)
        if outcome.status == "gone":
            return  # Se borró aquí; en un momento se le dice allá.
        if outcome.status == "refused":
            tally.waiting += 1  # Una cosa rara no detiene a las demás.
            return
        if outcome.status != "ok":
            raise PeerError("Algo cambió aquí mientras llegaba. Vuelve a intentarlo.")
        await self._store.repo.save_base(self._store.owner, key, arrived.rev, print_there)
        bases[key] = (arrived.rev, print_there)

    # --- Mandar ----------------------------------------------------------------

    async def _tell_gone(self, here: PeerState, tally: Tally) -> PeerState:
        while gone := await self._store.repo.gone_since(
                self._store.owner, here.gone_cursor, MAX_BATCH):
            await self._post(here, gone=[outer_id(Kind.FACT, row.id) for row in gone])
            here = replace(here, gone_cursor=gone[-1].rev)
            await self._save(here)
        return here

    async def _send(self, here: PeerState, tally: Tally) -> None:
        bases = await self._store.repo.bases(self._store.owner)
        batch: list[SharedThing] = []
        size = 0
        for kind in Kind:
            if kind.value not in self._kinds:
                continue
            for mine in await self._store.of_kind(kind):
                base = bases.get(self._store.key(mine.kind, mine.id))
                if base is not None and base[1] == mine.print:
                    continue
                if batch and (len(batch) == MAX_BATCH or size + len(mine.body) > _PUSH_CHARS):
                    await self._send_batch(here, batch, bases, tally)
                    batch, size = [], 0
                batch.append(mine)
                size += len(mine.body)
        if batch:
            await self._send_batch(here, batch, bases, tally)

    async def _send_batch(
        self, here: PeerState, batch: list[SharedThing], bases: dict[bytes, tuple[int, bytes]],
        tally: Tally, is_retry: bool = False,
    ) -> None:
        for mine in batch:
            if mine.file is not None:
                await self._send_file(mine.file, tally)
        answer = await self._post(here, things=[
            _wire(mine, bases.get(self._store.key(mine.kind, mine.id), (0, b""))[0])
            for mine in batch])
        again: list[SharedThing] = []
        for mine, result in zip(batch, answer["results"], strict=True):
            key = self._store.key(mine.kind, mine.id)
            if result["status"] == "ok":
                await self._store.repo.save_base(
                    self._store.owner, key, result["rev"], mine.print)
                bases[key] = (result["rev"], mine.print)
                tally.sent += 1
            elif result["status"] == "conflict":
                await self._take(_thing(result["current"]), bases, tally)
                merged = await self._store.get(mine.kind, mine.id)
                if merged is not None and merged.print != bases[key][1]:
                    again.append(merged)
            elif result["status"] == "gone":
                await self._store.forget([outer_id(mine.kind, mine.id)], _THERE)
                tally.forgotten += 1
            else:
                tally.waiting += 1
        if again and not is_retry:
            await self._send_batch(here, again, bases, tally, is_retry=True)
        else:
            tally.waiting += len(again)

    async def _post(
        self, here: PeerState, things: list[dict] | None = None, gone: list[str] | None = None
    ) -> dict:
        return await self._ask("POST", "/cosas", json={
            "epoch": here.epoch, "things": things or [], "gone": gone or []})

    # --- Archivos ----------------------------------------------------------------

    async def _send_file(self, file: FileRef, tally: Tally) -> None:
        if await self._store.has_file(file.sha256) is None:
            return
        response = await self._http.head(f"{BASE}/archivos/{file.sha256}")
        if response.status_code != 404:
            return
        await self._ask("PUT", f"/archivos/{file.sha256}", content=self._chunks(file.sha256),
                        headers={"Content-Length": str(file.size)}, timeout=300)
        tally.files += 1

    async def _chunks(self, sha256: str) -> AsyncIterator[bytes]:
        pieces = self._store.read_file(sha256)
        while (piece := await asyncio.to_thread(next, pieces, None)) is not None:
            yield piece

    async def _bring_files(self, tally: Tally) -> None:
        for kind in Kind:
            for mine in await self._store.of_kind(kind):
                if mine.file is None or await self._store.has_file(mine.file.sha256) is not None:
                    continue
                try:
                    await self._bring_file(mine.file)
                    tally.files += 1
                except (SharedMemoryError, httpx.HTTPError) as error:
                    logger.warning("Un archivo no llegó (%s).", type(error).__name__)
                    tally.waiting += 1

    async def _bring_file(self, file: FileRef) -> None:
        self._store.vault.check_room(file.size)
        writer = self._store.vault.writer(file.sha256)
        try:
            async with self._http.stream(
                    "GET", f"{BASE}/archivos/{file.sha256}", timeout=300) as response:
                if response.status_code != 200:
                    raise PeerError("Ese archivo ya no está allá.")
                async for piece in response.aiter_bytes():
                    if writer.size + len(piece) > file.size:
                        raise RefusedError("El archivo pesa más de lo que dijo.")
                    writer.write(piece)
            await self._store.keep_file(file.sha256, writer)
        except BaseException:
            writer.discard()
            raise

    # --- La línea -------------------------------------------------------------------

    async def _ask(self, method: str, path: str, **options) -> dict:
        try:
            response = await self._http.request(method, BASE + path, **options)
        except httpx.HTTPError:
            raise PeerError("La Raspberry no contesta. Lo de aquí sigue guardado.") from None
        try:
            answer = response.json()
        except ValueError:
            answer = {}
        if response.status_code != 200 or answer.get("status") != "ok":
            raise PeerError(answer.get("text") or "La Raspberry contestó algo que no se entiende.")
        return answer


def merge(kind: Kind, mine: str, his: str) -> str:
    """Los dos la cambiaron. Un recuerdo se queda con lo último que se dijo; de lo
    demás, que aquí no se edita, vale lo de la Raspberry."""
    if kind is Kind.FACT:
        ours, theirs = Fact.read(mine), Fact.read(his)
        # Con la misma hora, los dos lados escogen el mismo.
        return max((ours.changed_at, mine), (theirs.changed_at, his))[1]
    return his


def _wire(thing: SharedThing, base: int) -> dict:
    value = {"kind": thing.kind.value, "id": outer_id(thing.kind, thing.id), "base": base,
             "body": thing.body}
    if thing.file is not None:
        value["file"] = vars(thing.file)
    return value


def _thing(value: dict) -> SharedThing | None:
    try:
        kind = Kind(value["kind"])
    except ValueError:
        return None
    file = value.get("file")
    return SharedThing(kind=kind, id=value["id"], body=value["body"],
                       file=None if file is None else FileRef(**file), rev=value["rev"])


def file_ref(data: bytes, suffix: str) -> FileRef:
    return FileRef(hashlib.sha256(data).hexdigest(), suffix, len(data))
