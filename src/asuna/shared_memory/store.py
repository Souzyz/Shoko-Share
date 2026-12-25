"""La copia principal: qué hay, qué cambió y qué se borró.

Reglas:
- El contenido va cifrado en la base; los ids y las huellas, como digest con clave.
- Una cosa entra solo si se hizo sobre lo último que hay (`base`). Si no, se
  devuelve lo que hay y quien la mandó lo junta y la vuelve a mandar.
- Mandar dos veces lo mismo no cambia nada: una respuesta perdida se reintenta.
- Lo borrado gana siempre.
- Los recuerdos privados de la PC salen velados hacia el iPhone y la Mac. Lo que
  se dijo en uno de esos dos, sí se ve en el otro.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Awaitable, Callable, Iterator, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from asuna.security.crypto import FieldCrypto
from asuna.security.keyed_digest import DOMAIN_SHARED, KeyedDigest
from asuna.shared_memory.files import Vault, Writer
from asuna.shared_memory.models import (
    GONE_KINDS, MAX_FILE_BYTES, DeviceKind, Fact, FileRef, Kind, RefusedError, SharedThing, Thing,
    check_body, clean_id, gone_id,
)
from asuna.storage.repos.shared_memory import GoneRow, Put, SharedMemoryRepo, SharedRow
from asuna.storage.timefmt import utc_now

# Lo que un archivo subido espera a que llegue la cosa que lo usa.
UNUSED_FILE_LIFE = timedelta(days=1)
# Una entrega más grande que esto se parte: por la red del celular, un corte cuesta poco.
MAX_PAGE_BYTES = 4 << 20


@dataclass(frozen=True)
class Outcome:
    """Qué pasó con una cosa: ok | conflict | gone | no_file | refused."""

    status: str
    rev: int = 0
    current: SharedThing | None = None


@dataclass(frozen=True)
class Page:
    things: tuple[SharedThing, ...]
    gone: tuple[GoneRow, ...]
    reached: int
    more: bool


class SharedStore:
    def __init__(
        self, repo: SharedMemoryRepo, crypto: FieldCrypto, digest: KeyedDigest, vault: Vault, *,
        owner_id: str, clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self.repo = repo
        self._crypto = crypto
        self._digest = digest
        self.vault = vault
        self.owner = owner_id
        self._clock = clock
        self._changed = asyncio.Event()
        # Lo que se hace antes de decir qué hay: el puente con `memories`.
        self.before_reading: Callable[[], Awaitable[None]] | None = None

    # --- Llaves y sobres --------------------------------------------------

    def _mac(self, use: str, data: str) -> bytes:
        return self._digest.digest(DOMAIN_SHARED, self.owner, use, data)

    def key(self, kind: Kind, thing_id: str) -> bytes:
        return self._mac("thing", f"{kind.value}\0{thing_id}")

    def file_key(self, sha256: str) -> bytes:
        return self._mac("file", sha256)

    def print_of(self, body: str) -> bytes:
        return self._mac("print", body)

    def _seal(self, value: dict) -> bytes:
        return self._crypto.encrypt(json.dumps(value, ensure_ascii=False).encode("utf-8"))

    def _open(self, data: bytes) -> dict:
        return json.loads(self._crypto.decrypt(data))

    def open(self, row: SharedRow) -> SharedThing:
        payload = self._open(row.payload)
        kind = Kind(row.kind)
        if self.key(kind, payload["id"]) != row.key:
            raise RefusedError("Una cosa guardada no corresponde a su lugar.")
        file = None if row.file_info is None else FileRef(**self._open(row.file_info))
        return SharedThing(
            kind=kind, id=payload["id"], body=payload["body"], file=file, rev=row.rev,
            device_id=row.device_id, changed_at=row.changed_at, print=row.print)

    def _row(self, thing: Thing, device_id: str) -> SharedRow:
        file = thing.file
        return SharedRow(
            key=self.key(thing.kind, thing.id), kind=thing.kind.value, rev=0, device_id=device_id,
            changed_at=self._clock(), print=self.print_of(thing.body),
            payload=self._seal({"id": thing.id, "body": thing.body}),
            file_key=None if file is None else self.file_key(file.sha256),
            file_info=None if file is None else self._seal(vars(file)))

    # --- Leer --------------------------------------------------------------

    async def state(self) -> tuple[str, int]:
        await self.refresh()
        return await self.repo.state(self.owner)

    async def refresh(self) -> None:
        if self.before_reading is not None:
            await self.before_reading()

    async def get(self, kind: Kind, thing_id: str) -> SharedThing | None:
        row = await self.repo.get(self.owner, self.key(kind, clean_id(kind, thing_id)))
        return None if row is None else self.open(row)

    async def of_kind(self, kind: Kind) -> list[SharedThing]:
        return [self.open(row) for row in await self.repo.of_kind(self.owner, kind.value)]

    async def changes(
        self, since: int, viewer: DeviceKind, limit: int = 200, max_bytes: int = MAX_PAGE_BYTES
    ) -> Page:
        await self.refresh()
        rows, gone, reached, more = await self.repo.changes(self.owner, since, limit, max_bytes)
        return Page(tuple(veiled(self.open(row), viewer) for row in rows), tuple(gone), reached, more)

    async def wait(self, since: int, seconds: float, is_over: Callable[[], Awaitable[bool]]) -> None:
        """Hasta que haya algo después de `since`. Se asoma cada segundo, porque
        otro proceso —la línea de comandos— también puede cambiar la base."""
        end = asyncio.get_running_loop().time() + seconds
        while asyncio.get_running_loop().time() < end and not await is_over():
            self._changed.clear()
            if (await self.state())[1] > since:
                return
            try:
                await asyncio.wait_for(self._changed.wait(), 1)
            except TimeoutError:
                pass

    # --- Escribir -----------------------------------------------------------

    async def put(
        self, things: Sequence[tuple[Thing, int]], device_id: str, viewer: DeviceKind = DeviceKind.PC
    ) -> list[Outcome]:
        """Cada cosa va con el cambio sobre el que se hizo; 0 si es nueva."""
        outcomes: list[Outcome | None] = []
        puts: list[Put] = []
        for thing, base in things:
            try:
                clean = replace(thing, id=clean_id(thing.kind, thing.id))
                check_body(clean.kind, clean.body)
                if clean.file is not None and not 0 <= clean.file.size <= MAX_FILE_BYTES:
                    raise RefusedError("Ese archivo pesa demasiado.")
                if clean.kind is Kind.FACT and viewer.is_app:
                    clean = replace(clean, body=Fact.read(clean.body).model_copy(
                        update={"in_apps": True}).body())
            except RefusedError:
                outcomes.append(Outcome("refused"))
                continue
            outcomes.append(None)
            puts.append(Put(self._row(clean, device_id), base,
                            clean.id if clean.kind.can_be_gone else None))
        done = iter(await self.repo.put(self.owner, puts) if puts else [])
        for index, known in enumerate(outcomes):
            if known is None:
                result = next(done)
                current = (None if result.current is None
                           else veiled(self.open(result.current), viewer))
                outcomes[index] = Outcome(result.status, result.rev, current)
        self._changed.set()
        return [outcome for outcome in outcomes if outcome is not None]

    async def forget(self, ids: Sequence[str], device_id: str) -> list[GoneRow]:
        """Borra por id, sin tener que decir qué era. Un id que nunca llegó
        también se apunta: su cosa puede venir en camino desde otro aparato."""
        clean = [gone_id(raw) for raw in ids]
        gone = [(one, [self.key(kind, one) for kind in GONE_KINDS]) for one in clean]
        done, unused = await self.repo.forget(self.owner, gone, device_id, self._clock())
        for key in unused:
            await asyncio.to_thread(self.vault.remove, key)
        self._changed.set()
        return done

    # --- Archivos -----------------------------------------------------------

    async def has_file(self, sha256: str) -> int | None:
        size = await self.repo.file_size(self.owner, self.file_key(sha256))
        return size if size is not None and self.vault.path(self.file_key(sha256)).is_file() else None

    async def keep_file(self, sha256: str, writer: Writer) -> None:
        key = self.file_key(sha256)
        await asyncio.to_thread(writer.finish, self.vault.path(key))
        await self.repo.add_file(self.owner, key, writer.size, self._clock())

    def read_file(self, sha256: str) -> Iterator[bytes]:
        return self.vault.read(self.file_key(sha256), sha256)

    async def tidy(self) -> int:
        """Quita los archivos que nadie usa. Devuelve cuántos eran."""
        unused = await self.repo.drop_unused_files(self.owner, self._clock() - UNUSED_FILE_LIFE)
        for key in unused:
            await asyncio.to_thread(self.vault.remove, key)
        return len(unused)

    async def start_over(self) -> str:
        """Estrena época: todos los aparatos vuelven a comparar lo que tienen."""
        epoch = uuid.uuid4().hex
        await self.repo.set_epoch(self.owner, epoch)
        self._changed.set()
        return epoch


def veiled(thing: SharedThing, viewer: DeviceKind) -> SharedThing:
    """Sin lo que dice, si es un recuerdo privado y ese aparato no los guarda."""
    if thing.kind is not Kind.FACT or viewer.sees_private:
        return thing
    fact = Fact.read(thing.body)
    if fact.in_apps or not fact.is_private:
        return thing
    return replace(thing, body=fact.model_copy(update={"text": None}).body())
