"""Derived encrypted memory index: real storage/gates/correction/forgetting.

Deterministic encoder doubles exercise contracts only. The separate pinned
CPU model evaluation is required to establish paraphrase quality.
"""
from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest

from test_memoria_m1_recuperacion import BASE, CRYPTO, DIGEST, insertar_activo

from asuna.core.memory.models import (
    AccessIntent, CategoryGeneral, MemoryAccessContext, MemoryCandidate,
    MemoryClass, ProvenanceKind, Sensitivity,
)
from asuna.core.memory.retrieval import MemoryRetrievalService
from asuna.core.memory.semantic import MemorySemanticRetrieval
from asuna.core.memory.semantic_encoder import EncoderUnavailable, normalized
from asuna.core.memory.service import MemoryService
from asuna.storage.db import Database
from asuna.storage.migrations_runner import apply_migrations
from asuna.storage.repos.memories import MemoriesRepo
from asuna.storage.repos.memory_semantic import MemorySemanticRepo
from asuna.storage.repos.memory_exclusions import MemoryExclusionsRepo
from asuna.storage.repos.proposal_reservations import ProposalReservationsRepo


class Encoder:
    model_id = "test-only-two-dimensions-v1"
    dimensions = 2

    def __init__(self):
        self.calls = []

    async def encode(self, texts):
        self.calls.append(tuple(texts))
        return tuple((1., 0.) if "quiet" in text or "silencio" in text else (0., 1.) for text in texts)


@pytest.fixture
async def db(tmp_path):
    db = Database(tmp_path / "semantic.sqlite")
    await apply_migrations(db)
    yield db
    await db.close()


async def memory(db, content="Prefiero estudiar en silencio", *, sensitivity=Sensitivity.EVERYDAY,
                 category=CategoryGeneral.COTIDIANO, owner="max"):
    return await insertar_activo(db, content=content, sensitivity=sensitivity,
                                category=category, owner=owner, at=BASE)


def retrieval(db, encoder, **kwargs):
    semantic = MemorySemanticRetrieval(MemorySemanticRepo(db), CRYPTO, encoder, **kwargs)
    return MemoryRetrievalService(MemoriesRepo(db), CRYPTO, DIGEST, semantic=semantic)


async def test_paraphrase_uses_existing_retrieved_memory_and_cached_ciphertext(db):
    mid = await memory(db)
    encoder = Encoder()
    service = retrieval(db, encoder)
    found = await service.retrieve(MemoryAccessContext(owner_id="max"), "quiet")
    assert [m.memory_id for m in found] == [mid]
    assert found[0].row_version == 1
    assert found[0].content == "Prefiero estudiar en silencio"
    index = await db.fetch_one("SELECT * FROM memory_semantic")
    assert type(index["payload_ciphertext"]) is bytes
    assert b"silencio" not in index["payload_ciphertext"]
    assert b"vector" not in index["payload_ciphertext"]
    before = len(encoder.calls)
    await service.retrieve(MemoryAccessContext(owner_id="max"), "quiet")
    assert encoder.calls[before:] == [("quiet",)]


async def test_no_irrelevant_match_and_no_lexical_fallback_after_measured_rejection(db):
    await memory(db)
    service = retrieval(db, Encoder())
    assert await service.retrieve(MemoryAccessContext(owner_id="max"), "estudiar volcanes") == ()


@pytest.mark.parametrize("intent,expected", [
    (AccessIntent.AMBIENT, {"everyday", "personal"}),
    (AccessIntent.DIRECT_QUERY, {"everyday", "personal", "private"}),
    (AccessIntent.DIRECT_QUERY_CONFIRMED, {"everyday", "personal", "private", "highly_sensitive"}),
])
async def test_gates_apply_before_decrypt_or_encode_and_owner_isolated(db, intent, expected):
    for sensitivity in Sensitivity:
        await memory(db, f"silencio {sensitivity.value}", sensitivity=sensitivity)
    await memory(db, "silencio OTHER_OWNER", owner="other")
    encoder = Encoder()
    semantic = MemorySemanticRetrieval(MemorySemanticRepo(db), CRYPTO, encoder)
    opened = []
    original = semantic._envelope.open

    def opening(ciphertext, **kwargs):
        opened.append(kwargs["expected_sensitivity"].value)
        return original(ciphertext, **kwargs)

    semantic._envelope.open = opening
    result = await semantic.search(MemoryAccessContext(owner_id="max", access_intent=intent), "quiet")
    assert set(opened) == expected
    assert {row.sensitivity for row in result.rows} == expected
    assert all("OTHER_OWNER" not in text for call in encoder.calls for text in call)


async def test_requested_category_filters_before_indexing(db):
    await memory(db, "silencio de biblioteca", category=CategoryGeneral.OTROS)
    mid = await memory(db, "silencio de estudio")
    encoder = Encoder()
    found = await retrieval(db, encoder).retrieve(
        MemoryAccessContext(owner_id="max", requested_category=CategoryGeneral.COTIDIANO), "quiet")
    assert [row.memory_id for row in found] == [mid]
    assert all("biblioteca" not in text for call in encoder.calls for text in call)


async def test_correction_trigger_drops_index_in_same_transaction_and_rollback_restores(db):
    mid = await memory(db)
    await retrieval(db, Encoder()).retrieve(MemoryAccessContext(owner_id="max"), "quiet")

    def write(conn):
        conn.execute("BEGIN")
        conn.execute("UPDATE memories SET row_version = row_version + 1 WHERE id = ?", (mid,))
        assert conn.execute("SELECT count(*) FROM memory_semantic").fetchone()[0] == 0
        conn.execute("ROLLBACK")
        assert conn.execute("SELECT count(*) FROM memory_semantic").fetchone()[0] == 1
    await db.run(write)
    await db.execute("UPDATE memories SET row_version = row_version + 1 WHERE id = ?", (mid,))
    assert await db.fetch_one("SELECT 1 FROM memory_semantic") is None


async def test_forget_cascades_derived_index_and_rejects_late_encode(db):
    mid = await memory(db)
    encoder = Encoder()
    await retrieval(db, encoder).retrieve(MemoryAccessContext(owner_id="max"), "quiet")
    repo = MemoriesRepo(db)
    old = await repo.get("max", mid)
    derived = await db.fetch_one("SELECT payload_ciphertext FROM memory_semantic")
    assert await repo.forget_one("max", mid, "cotidiano", BASE + timedelta(minutes=1), expected_version=1)
    assert await db.fetch_one("SELECT 1 FROM memory_semantic") is None
    assert not await MemorySemanticRepo(db).put_if_current(old, encoder.model_id, derived[0])
    assert await retrieval(db, encoder).retrieve(MemoryAccessContext(owner_id="max"), "quiet") == ()


async def test_bulk_forget_also_removes_index(db):
    await memory(db)
    await retrieval(db, Encoder()).retrieve(MemoryAccessContext(owner_id="max"), "quiet")
    assert await MemoriesRepo(db).forget_where("max", BASE, "category_forgotten", category_general="cotidiano") == 1
    assert await db.fetch_one("SELECT 1 FROM memory_semantic") is None


async def test_confirmed_correction_reindexes_new_content_and_provenance(db):
    service = MemoryService(MemoriesRepo(db), MemoryExclusionsRepo(db),
        ProposalReservationsRepo(db), CRYPTO, DIGEST, owner_id="max", clock=lambda: BASE)
    await service.propose("s1", MemoryCandidate(content="Prefiero estudiar en silencio",
        memory_class=MemoryClass.PREFERENCE, provenance_kind=ProvenanceKind.EXPLICIT_REQUEST))
    confirmed = await service.confirm("s1")
    mid = confirmed.view.id
    recall = retrieval(db, Encoder())
    assert len(await recall.retrieve(MemoryAccessContext(owner_id="max"), "quiet")) == 1
    await service.propose_correction("s2", mid, "Prefiero estudiar geología")
    changed = await service.confirm("s2")
    assert changed.view.id == mid
    assert await db.fetch_one("SELECT 1 FROM memory_semantic") is None
    assert await recall.retrieve(MemoryAccessContext(owner_id="max"), "quiet") == ()
    found = await recall.retrieve(MemoryAccessContext(owner_id="max"), "geología")
    assert len(found) == 1
    assert found[0].content == "Prefiero estudiar geología"
    assert found[0].provenance_kind is ProvenanceKind.CORRECTION
    assert found[0].row_version > 1


async def test_derivative_cannot_be_transplanted_or_replayed(db):
    a = await memory(db)
    b = await memory(db, "Prefiero estudiar geología")
    enc = Encoder()
    semantic = MemorySemanticRetrieval(MemorySemanticRepo(db), CRYPTO, enc)
    await semantic.search(MemoryAccessContext(owner_id="max"), "quiet")
    payload = (await db.fetch_one("SELECT payload_ciphertext FROM memory_semantic WHERE memory_id = ?", (a,)))[0]
    b_row = await MemoriesRepo(db).get("max", b)
    assert semantic._open(b_row, payload) is None
    a_row = await MemoriesRepo(db).get("max", a)
    assert semantic._open(a_row.model_copy(update={"row_version": 2}), payload) is None
    assert semantic._open(a_row.model_copy(update={"sensitivity": "private"}), payload) is None
    assert semantic._open(a_row.model_copy(update={"owner_id": "other"}), payload) is None
    assert semantic._open(a_row.model_copy(update={"content_ciphertext": b"changed"}), payload) is None


@pytest.mark.parametrize("query", ["quiet", "silencio"])
async def test_correction_during_encode_cannot_publish_old_vector(db, query):
    mid = await memory(db)
    entered = asyncio.Event()
    proceed = asyncio.Event()

    class Delayed(Encoder):
        async def encode(self, texts):
            if any(text.startswith("Prefiero") for text in texts):
                entered.set()
                await proceed.wait()
            return await super().encode(texts)

    pending = asyncio.create_task(retrieval(db, Delayed()).retrieve(MemoryAccessContext(owner_id="max"), query))
    await entered.wait()
    await db.execute("UPDATE memories SET row_version = row_version + 1 WHERE id = ?", (mid,))
    proceed.set()
    assert await pending == ()
    assert await db.fetch_one("SELECT 1 FROM memory_semantic") is None


async def test_missing_encoder_preserves_existing_lexical_path(db):
    mid = await memory(db)

    class Missing(Encoder):
        async def encode(self, texts):
            raise EncoderUnavailable("Missing synthetic backend")

    result = await retrieval(db, Missing()).retrieve(MemoryAccessContext(owner_id="max"), "silencio")
    assert [m.memory_id for m in result] == [mid]
    assert await db.fetch_one("SELECT 1 FROM memory_semantic") is None


async def test_cancelled_encode_writes_no_partial_index(db):
    await memory(db)
    entered = asyncio.Event()

    class Waiting(Encoder):
        async def encode(self, texts):
            if any("silencio" in text for text in texts):
                entered.set()
                await asyncio.Event().wait()
            return await super().encode(texts)

    pending = asyncio.create_task(retrieval(db, Waiting()).retrieve(MemoryAccessContext(owner_id="max"), "quiet"))
    await entered.wait()
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert await db.fetch_one("SELECT 1 FROM memory_semantic") is None


async def test_indexing_bound_and_stable_warm_ranking(db):
    ids = [await memory(db, f"silencio {i}") for i in range(4)]
    semantic = MemorySemanticRetrieval(MemorySemanticRepo(db), CRYPTO, Encoder(), max_new_vectors=2)
    first = await semantic.search(MemoryAccessContext(owner_id="max"), "quiet")
    assert first.indexed == 2 and not first.complete
    second = await semantic.search(MemoryAccessContext(owner_id="max"), "quiet")
    assert second.indexed == 2 and second.complete
    assert [row.id for row in second.rows] == sorted(ids)
    assert "vector" not in repr(second)


@pytest.mark.parametrize("values", [(float("nan"), 1.), (float("inf"), 1.), (0., 0.), (1.,)])
def test_nonfinite_zero_or_wrong_shape_vectors_fail_closed(values):
    with pytest.raises(ValueError):
        normalized(values, 2)
