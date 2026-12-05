"""M2-C · controles de conservación: pasan sobre el padre y con M2-C.

Fijan lo que M2-C NO cambia. Solo API que ya existía en el padre:

- una recuperación compuesta SIN lector de enlaces es exactamente M1, aunque
  la base tenga enlaces activos y vigentes: cero sentencias sobre
  `memory_links`;
- M1 conserva su conducta ante un recuerdo grande (se salta y sigue), un
  sobre roto (se omite) y un presupuesto insuficiente;
- el bloque de directos es el de M1-B byte a byte;
- la petición real de `ConversationService` sin lector no incorpora
  relacionados.

Datos ficticios, clave efímera, bases desechables.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from asuna.core.context_assembler import REFERENCE_DATA_OPEN, select_memory_block
from asuna.core.conversation import ConversationService
from asuna.core.memory.canonicalize import canonicalize, extract_terms
from asuna.core.memory.capability import MemoryCapability
from asuna.core.memory.envelope import MemoryEnvelopeCrypto
from asuna.core.memory.links import link_endpoint_digest
from asuna.core.memory.models import (
    CategoryGeneral,
    MemoryAccessContext,
    MemoryClass,
    MemoryEnvelope,
    MemoryLinkEnvelope,
    ProvenanceKind,
    RetrievedMemory,
    Sensitivity,
)
from asuna.core.memory.retrieval import MemoryRetrievalService
from asuna.core.memory.service import MemoryService
from asuna.core.scope_guard import ScopeGuard
from asuna.core.session import SessionService
from asuna.llm.gateway import LLMGateway
from asuna.llm.providers.fake import FakeProvider
from asuna.memory.store import WorkingMemoryService
from asuna.persona.loader import PersonaLoader
from asuna.security.crypto import FieldCrypto
from asuna.security.keyed_digest import DOMAIN_CANONICAL, DOMAIN_SEARCH, KeyedDigest
from asuna.security.secrets import generate_master_key
from asuna.storage.db import Database
from asuna.storage.migrations_runner import apply_migrations
from asuna.storage.repos.context_cutoff import ContextCutoffRepo
from asuna.storage.repos.memories import MemoriesRepo, MemoryRow
from asuna.storage.repos.memory_exclusions import MemoryExclusionsRepo
from asuna.storage.repos.memory_links import MemoryLinkRow, MemoryLinksRepo, canonical_pair
from asuna.storage.repos.memory_records import MemoryRecordsRepo
from asuna.storage.repos.memory_selections import MemorySelectionsRepo
from asuna.storage.repos.proposal_reservations import ProposalReservationsRepo
from asuna.storage.repos.session_state import SessionStateRepo

BASE = datetime(2026, 7, 22, 16, 0, 0, tzinfo=timezone.utc)
KEY = generate_master_key().encode("ascii")
CRYPTO = FieldCrypto(KEY)
DIGEST = KeyedDigest(KEY)
SOBRE = MemoryEnvelopeCrypto(CRYPTO)
CTX = MemoryAccessContext(owner_id="max")


async def make_db(tmp_path: Path) -> Database:
    db = Database(tmp_path / "asuna.db")
    await apply_migrations(db)
    return db


async def recuerdo(db: Database, content: str, *, minutos: int = 0, memory_id: str | None = None) -> str:
    mid = memory_id or uuid.uuid4().hex
    at = BASE + timedelta(minutes=minutos)
    env = MemoryEnvelope(memory_id=mid, owner_id="max", memory_class=MemoryClass.PREFERENCE,
                         sensitivity=Sensitivity.EVERYDAY,
                         provenance_kind=ProvenanceKind.EXPLICIT_REQUEST,
                         provenance_at=at.date().isoformat(), content=content)
    row = MemoryRow(id=mid, owner_id="max", status="active", **{"class": "preference"},
                    sensitivity="everyday", content_ciphertext=SOBRE.seal(env),
                    canonical_hmac=DIGEST.digest(DOMAIN_CANONICAL, "max", "preference",
                                                 canonicalize(content)),
                    category_general=CategoryGeneral.COTIDIANO.value, created_at=at,
                    updated_at=at, confirmed_at=at, row_version=1, idempotency_key=f"mem:max:{mid}")
    await MemoriesRepo(db).insert_proposal(
        row, tuple(DIGEST.digest(DOMAIN_SEARCH, "max", "", t) for t in extract_terms(content)))
    return mid


async def enlace(db: Database, a: str, b: str) -> str:
    lid = uuid.uuid4().hex
    env = MemoryLinkEnvelope(link_id=lid, owner_id="max", a_id=a, b_id=b, a_version=1,
                             b_version=1, provenance_at=BASE.date().isoformat())
    low, high = canonical_pair(link_endpoint_digest(DIGEST, "max", a),
                               link_endpoint_digest(DIGEST, "max", b))
    await MemoryLinksRepo(db).insert(MemoryLinkRow(
        id=lid, owner_id="max", status="active", endpoint_low=low, endpoint_high=high,
        payload_ciphertext=CRYPTO.encrypt(env.model_dump_json().encode("utf-8")),
        created_at=BASE, updated_at=BASE, expires_at=None, session_id=None, row_version=1))
    return lid


def m1(db: Database, *, max_retrieved: int = 6, max_chars: int = 1500) -> MemoryRetrievalService:
    return MemoryRetrievalService(MemoriesRepo(db), CRYPTO, DIGEST,
                                  max_retrieved=max_retrieved, max_retrieval_chars=max_chars)


class TestSinLectorEsM1:
    async def test_con_enlaces_vigentes_en_la_base_no_se_siguen(self, tmp_path: Path) -> None:
        db = await make_db(tmp_path)
        try:
            a = await recuerdo(db, "me gusta el jazz del sabado")
            b = await recuerdo(db, "la tienda de discos de la esquina")
            await enlace(db, a, b)
            sentencias: list[str] = []
            await db.run(lambda conn: conn.set_trace_callback(sentencias.append))
            got = await m1(db).retrieve(CTX, "jazz")
            await db.run(lambda conn: conn.set_trace_callback(None))
            assert [m.memory_id for m in got] == [a]
            assert all(type(m) is RetrievedMemory for m in got)
            assert not [s for s in sentencias if "memory_links" in s]
        finally:
            await db.close()


class TestConductaDeM1:
    async def test_un_recuerdo_grande_se_salta_y_sigue_con_uno_menor(self, tmp_path: Path) -> None:
        db = await make_db(tmp_path)
        try:
            grande = await recuerdo(db, "el jazz " + "largo " * 10, minutos=2)
            chico = await recuerdo(db, "el jazz corto", minutos=1)
            got = await m1(db, max_chars=20).retrieve(CTX, "jazz")
            assert [m.memory_id for m in got] == [chico]
            assert grande not in [m.memory_id for m in got]
        finally:
            await db.close()

    async def test_un_sobre_roto_se_omite_y_sigue(self, tmp_path: Path) -> None:
        db = await make_db(tmp_path)
        try:
            roto = await recuerdo(db, "el jazz del sabado", minutos=2)
            sano = await recuerdo(db, "el jazz del domingo", minutos=1)
            await db.execute("UPDATE memories SET content_ciphertext = x'00' WHERE id = ?", (roto,))
            got = await m1(db).retrieve(CTX, "jazz")
            assert [m.memory_id for m in got] == [sano]
        finally:
            await db.close()

    async def test_sin_presupuesto_no_entra_nada(self, tmp_path: Path) -> None:
        db = await make_db(tmp_path)
        try:
            await recuerdo(db, "el jazz del sabado")
            assert await m1(db, max_chars=3).retrieve(CTX, "jazz") == ()
        finally:
            await db.close()


class TestRepresentacionDeDirectos:
    def test_el_bloque_de_directos_es_el_de_m1b(self) -> None:
        d = RetrievedMemory(memory_id="a" * 32, memory_class=MemoryClass.PREFERENCE,
                            sensitivity=Sensitivity.EVERYDAY, date="2026-07-22",
                            provenance_kind=ProvenanceKind.CORRECTION, content="el jazz")
        sel = select_memory_block([d], 1500)
        assert sel.text == (
            "[recuerdos]\n"
            f"[recuerdo] id={'a' * 32} clase=preference fecha=2026-07-22 origen=correccion_de_max\n"
            "el jazz\n[fin_recuerdo]\n"
            "[fin_recuerdos]"
        )
        assert sel.included_ids == ("a" * 32,)


class TestPeticionRealSinLector:
    async def test_la_peticion_no_incorpora_relacionados(self, tmp_path: Path) -> None:
        persona = tmp_path / "persona"
        persona.mkdir()
        for n, c in {"principios.md": "# Principios\nSoy Shoko.",
                     "comunicacion.md": "# Comunicación\nClara.",
                     "preferencias.yaml": "idioma:\n  principal: es-MX\n",
                     "limites.md": "# Límites\nNo invento."}.items():
            (persona / n).write_text(c, encoding="utf-8")
        db = await make_db(tmp_path)
        try:
            a = await recuerdo(db, "me gusta el jazz del sabado")
            b = await recuerdo(db, "la tienda de discos de la esquina")
            await enlace(db, a, b)
            svc = MemoryService(MemoriesRepo(db), MemoryExclusionsRepo(db), ProposalReservationsRepo(db),
                                CRYPTO, DIGEST, owner_id="max", selections=MemorySelectionsRepo(db),
                                clock=lambda: BASE)
            provider = FakeProvider(capture_requests=True)
            conv = ConversationService(
                persona_loader=PersonaLoader(persona), session=SessionService(SessionStateRepo(db)),
                working_memory=WorkingMemoryService(MemoryRecordsRepo(db), ttl_hours=36),
                gateway=LLMGateway(provider), scope_guard=ScopeGuard(),
                memories=MemoryCapability(svc, "max"), memory_retrieval=m1(db),
                cutoff_repo=ContextCutoffRepo(db), owner_id="max")
            await conv.handle("s1", "¿pongo jazz hoy?", now=BASE + timedelta(hours=1))
            request = provider.captured_requests[-1]
            ref = [m.content for m in request.messages if m.content.startswith(REFERENCE_DATA_OPEN)]
            assert len(ref) == 1
            assert "me gusta el jazz del sabado" in ref[0]
            assert "la tienda de discos" not in ref[0] and "via=" not in ref[0]
        finally:
            await db.close()
