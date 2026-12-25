"""Los recuerdos de Shoko (`memories`) entran y salen de la memoria compartida.

`memories` sigue siendo la autoridad de lo que Shoko sabe al platicar. Este puente
hace que lo que se guarda, corrige u olvida ahí llegue a los demás aparatos, y que
lo que ellos cambien llegue ahí. El id es el mismo en los dos lados.

Reglas:
- Lo olvidado en cualquier lado se olvida en todos, aunque el otro lo haya corregido.
- Si se corrigió en los dos, vale lo último.
- Dos recuerdos que dicen lo mismo son uno: se queda el más viejo.
- Nada baja de sensibilidad al viajar.
- Lo que parece una contraseña no entra a `memories`.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from asuna.core.memory.canonicalize import canonicalize, extract_terms, normalize_content
from asuna.core.memory.classify import classify
from asuna.core.memory.envelope import MemoryEnvelopeCrypto
from asuna.core.memory.intent import infer_class
from asuna.core.memory.links import link_endpoint_digest
from asuna.core.memory.models import (
    MemoryClass, MemoryEnvelope, MemoryStatus, ProvenanceKind, Sensitivity,
)
from asuna.security.crypto import FieldCrypto
from asuna.security.keyed_digest import DOMAIN_CANONICAL, DOMAIN_SEARCH, KeyedDigest
from asuna.security.redaction import contains_secret_material
from asuna.shared_memory.models import Fact, Kind, SharedThing, Thing, from_millis, to_millis
from asuna.shared_memory.store import SharedStore
from asuna.storage.repos.memories import MemoriesRepo, MemoryRow
from asuna.storage.repos.shared_memory import FactLink
from asuna.storage.timefmt import utc_now

logger = logging.getLogger(__name__)

# Quién firma lo que sale de `memories`.
HERE = "shoko"
_ORDER = list(Sensitivity)


@dataclass(frozen=True)
class Known:
    """Un recuerdo activo, abierto."""

    row: MemoryRow
    envelope: MemoryEnvelope

    @property
    def fact(self) -> Fact:
        return Fact(
            id=uuid.UUID(hex=self.row.id), text=self.envelope.content,
            date=to_millis(self.row.created_at), changed_at=to_millis(self.row.updated_at),
            memory_class=self.envelope.memory_class, sensitivity=self.envelope.sensitivity)


class MemoryBridge:
    def __init__(
        self, store: SharedStore, memories: MemoriesRepo, crypto: FieldCrypto, digest: KeyedDigest,
        *, review_days: int = 90, clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self._store = store
        self._memories = memories
        self._envelopes = MemoryEnvelopeCrypto(crypto)
        self._digest = digest
        self._owner = store.owner
        self._review = timedelta(days=review_days)
        self._clock = clock
        self._lock = asyncio.Lock()

    async def catch_up(self) -> None:
        """Barato si no hay nada que pasar."""
        if not await self._store.repo.fact_news(self._owner, Kind.FACT.value):
            return
        async with self._lock:
            await self._reconcile()

    async def canonical(self) -> dict[str, str]:
        """Los recuerdos activos en su forma canónica, para compararlos sin escribir."""
        return {row.id: canonicalize(self._open(row).envelope.content)
                for row in await self._memories.list_active(self._owner)}

    async def _reconcile(self) -> None:
        repo = self._store.repo
        links = await repo.fact_links(self._owner)
        known = {row.id: row for row in await self._memories.list_active(self._owner)}
        facts = {fact.id: fact for fact in await self._store.of_kind(Kind.FACT)}

        # 1. Lo olvidado, en cualquiera de los dos lados.
        for memory_id, link in list(links.items()):
            if await repo.is_gone(self._owner, memory_id):
                if memory_id in known:
                    await self._forget(known.pop(memory_id))
                await repo.unlink_fact(self._owner, memory_id)
                del links[memory_id]
            elif memory_id not in known and not link.apart:
                await self._store.forget([memory_id], HERE)
                await repo.unlink_fact(self._owner, memory_id)
                facts.pop(memory_id, None)
                del links[memory_id]

        # 2. Lo que cambió, de un lado o de los dos.
        for memory_id in {*known, *facts}:
            row, shared, link = known.get(memory_id), facts.get(memory_id), links.get(memory_id)
            here = row is not None and (link is None or link.seen_version != row.row_version)
            there = shared is not None and (link is None or link.fact_rev != shared.rev)
            if not here and not there:
                continue
            try:
                await self._pass(memory_id, row, shared, here, there)
            except Exception as error:  # noqa: BLE001 - uno dañado no detiene a los demás
                logger.warning("Un recuerdo no se pudo compartir (%s).", type(error).__name__)
                await self._set_apart(memory_id, row, shared)

    async def _pass(
        self, memory_id: str, row: MemoryRow | None, shared: SharedThing | None, here: bool, there: bool,
    ) -> None:
        mine = None if row is None else self._open(row).fact
        his = None if shared is None else Fact.read(shared.body)
        if mine is not None and his is not None and here and there:
            # Vale lo último. Si dicen lo mismo, da igual cuál.
            there = his.changed_at > mine.changed_at
            here = not there
        if here and row is not None and mine is not None:
            await self._send(row, mine, shared)
        elif there and his is not None and shared is not None:
            await self._receive(his, shared, row)

    # --- De aquí para allá -------------------------------------------------

    async def _send(self, row: MemoryRow, fact: Fact, shared: SharedThing | None) -> None:
        if await self._store.repo.is_gone(self._owner, row.id):
            return await self._forget(row)
        if shared is not None and Fact.read(shared.body).in_apps:
            fact = fact.model_copy(update={"in_apps": True})
        rev = await self._write(fact, 0 if shared is None else shared.rev)
        if rev is not None:
            await self._store.repo.link_fact(self._owner, FactLink(row.id, row.row_version, rev))

    async def _write(self, fact: Fact, base: int) -> int | None:
        [outcome] = await self._store.put(
            [(Thing(Kind.FACT, str(fact.id), fact.body()), base)], HERE)
        # Con un choque se vuelve a intentar en la siguiente vuelta.
        return outcome.rev if outcome.status == "ok" else None

    # --- De allá para acá ---------------------------------------------------

    async def _receive(self, fact: Fact, shared: SharedThing, row: MemoryRow | None) -> None:
        memory_id = fact.id.hex
        content = "" if fact.text is None else normalize_content(fact.text)
        if not fact.fits_memory or contains_secret_material(content, ()):
            if row is not None:
                await self._forget(row)
            return await self._store.repo.link_fact(
                self._owner, FactLink(memory_id, 0, shared.rev, apart=True))

        memory_class = fact.memory_class or infer_class(content)
        if row is not None:
            # La clase de un recuerdo no cambia al corregirlo.
            memory_class = MemoryClass(row.class_)
        category, sensitivity = classify(content, memory_class)
        if fact.sensitivity is not None:
            sensitivity = max(sensitivity, fact.sensitivity, key=_ORDER.index)

        version = None
        if row is not None:
            mine = self._open(row).envelope
            if (mine.content, mine.sensitivity) == (content, sensitivity):
                version = row.row_version  # Ya dice eso.
        if version is None:
            twin = await self._twin(fact.id.hex, content)
            if twin is not None:
                if await self._yields_to(twin, fact, row):
                    return
                fact = fact.model_copy(update={"in_apps": fact.in_apps or await self._is_in_apps(twin.id)})
            version = await self._keep(fact, content, memory_class, sensitivity, category.value, row)
        if version is None:
            return  # Cambió mientras tanto: en la siguiente vuelta se junta.

        # Los demás aparatos necesitan saber si es privado, y eso se decide aquí.
        rev = shared.rev
        complete = fact.model_copy(update={"memory_class": memory_class, "sensitivity": sensitivity})
        if complete.body() != shared.body:
            rev = await self._write(complete, shared.rev) or shared.rev
        await self._store.repo.link_fact(self._owner, FactLink(memory_id, version, rev))

    async def _yields_to(self, twin: MemoryRow, fact: Fact, row: MemoryRow | None) -> bool:
        """Ya hay otro que dice lo mismo: se queda el más viejo de los dos."""
        yields = (twin.created_at, twin.id) <= (from_millis(fact.date), fact.id.hex)
        lost_id, lost = (fact.id.hex, row) if yields else (twin.id, twin)
        if yields and fact.in_apps and not await self._is_in_apps(twin.id):
            # El iPhone ya lo sabía: que no se le esconda por quedarse con el otro.
            await self._show_in_apps(twin)
        if lost is not None:
            await self._forget(lost)
        await self._store.forget([lost_id], HERE)
        await self._store.repo.unlink_fact(self._owner, lost_id)
        return yields

    async def _is_in_apps(self, memory_id: str) -> bool:
        shared = await self._store.get(Kind.FACT, memory_id)
        return shared is not None and Fact.read(shared.body).in_apps

    async def _show_in_apps(self, row: MemoryRow) -> None:
        shared = await self._store.get(Kind.FACT, row.id)
        fact = self._open(row).fact if shared is None else Fact.read(shared.body)
        rev = await self._write(
            fact.model_copy(update={"in_apps": True}), 0 if shared is None else shared.rev)
        if rev is not None:
            await self._store.repo.link_fact(self._owner, FactLink(row.id, row.row_version, rev))

    async def _keep(
        self, fact: Fact, content: str, memory_class: MemoryClass, sensitivity: Sensitivity,
        category: str, row: MemoryRow | None,
    ) -> int | None:
        now = self._clock()
        created = from_millis(fact.date) if row is None else row.created_at
        envelope = MemoryEnvelope(
            memory_id=fact.id.hex, owner_id=self._owner, memory_class=memory_class,
            sensitivity=sensitivity, provenance_kind=ProvenanceKind.EXPLICIT_REQUEST,
            provenance_at=created.date().isoformat(), content=content)
        new = MemoryRow(
            id=fact.id.hex, owner_id=self._owner, status=MemoryStatus.ACTIVE.value,
            **{"class": memory_class.value}, sensitivity=sensitivity.value,
            content_ciphertext=self._envelopes.seal(envelope),
            canonical_hmac=self._canonical(memory_class, content),
            category_general=category, created_at=created,
            updated_at=from_millis(fact.changed_at), confirmed_at=now,
            review_due_at=now + self._review if sensitivity is Sensitivity.HIGHLY_SENSITIVE else None,
            idempotency_key=f"mem:{self._owner}:{fact.id.hex}")
        terms = tuple(self._digest.digest(DOMAIN_SEARCH, self._owner, "", term)
                      for term in extract_terms(content))
        return await self._memories.take_shared(
            new, terms, None if row is None else row.row_version, now)

    # --- Piezas ---------------------------------------------------------------

    def _open(self, row: MemoryRow) -> Known:
        return Known(row, self._envelopes.open(
            row.content_ciphertext, expected_memory_id=row.id, expected_owner=row.owner_id,
            expected_class=MemoryClass(row.class_), expected_sensitivity=Sensitivity(row.sensitivity)))

    def _canonical(self, memory_class: MemoryClass, content: str) -> bytes:
        return self._digest.digest(
            DOMAIN_CANONICAL, self._owner, memory_class.value, canonicalize(content))

    async def _twin(self, memory_id: str, content: str) -> MemoryRow | None:
        """Otro recuerdo que ya dice lo mismo, aunque se haya guardado con otra clase."""
        return await self._memories.same_content(
            self._owner, tuple(self._canonical(each, content) for each in MemoryClass), memory_id)

    async def _forget(self, row: MemoryRow) -> None:
        await self._memories.forget_one(
            self._owner, row.id, row.category_general, self._clock(),
            expected_version=row.row_version,
            link_endpoint=link_endpoint_digest(self._digest, self._owner, row.id))

    async def _set_apart(
        self, memory_id: str, row: MemoryRow | None, shared: SharedThing | None
    ) -> None:
        await self._store.repo.link_fact(self._owner, FactLink(
            memory_id, 0 if row is None else row.row_version,
            0 if shared is None else shared.rev, apart=True))
