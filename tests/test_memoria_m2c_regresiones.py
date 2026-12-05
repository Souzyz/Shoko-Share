"""M2-C · regresiones demostradas contra el padre (`682a74b`).

M2-C comparte UNA interpretación del sobre de enlace entre el servicio de
enlaces y la recuperación. Al extraerla, su conjunto de errores queda
cerrado en `LinkIntegrityError`. Sobre el padre, una carga sellada con los
dos extremos iguales hacía reventar el listado y la confirmación con un
`ValueError` en vez de tratarse como carga discordante.

Una carga guardada como TEXTO también revienta el listado y la
confirmación, pero antes de abrir el sobre: la valida el modelo de fila del
repositorio de M2-B1. M2-C no toca esa ruta; queda registrada como hallazgo.

Solo API que ya existía en el padre, para que el fallo sobre él sea de
CONDUCTA y no de importación. Alteraciones simuladas del almacenamiento: no
son vías accesibles al usuario.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from pathlib import Path

from asuna.core.memory.canonicalize import canonicalize, extract_terms
from asuna.core.memory.envelope import MemoryEnvelopeCrypto
from asuna.core.memory.links import MemoryLinkService, link_endpoint_digest
from asuna.core.memory.models import (
    CategoryGeneral,
    MemoryClass,
    MemoryEnvelope,
    MemoryLinkEnvelope,
    ProvenanceKind,
    Sensitivity,
)
from asuna.security.crypto import FieldCrypto
from asuna.security.keyed_digest import DOMAIN_CANONICAL, DOMAIN_SEARCH, KeyedDigest
from asuna.security.secrets import generate_master_key
from asuna.storage.db import Database
from asuna.storage.migrations_runner import apply_migrations
from asuna.storage.repos.memories import MemoriesRepo, MemoryRow
from asuna.storage.repos.memory_links import MemoryLinkRow, MemoryLinksRepo, canonical_pair
from asuna.storage.repos.proposal_reservations import ProposalReservationsRepo

BASE = datetime(2026, 7, 22, 16, 0, 0, tzinfo=timezone.utc)
KEY = generate_master_key().encode("ascii")
CRYPTO = FieldCrypto(KEY)
DIGEST = KeyedDigest(KEY)


async def preparar(tmp_path: Path) -> tuple[Database, MemoryLinkService, str, str]:
    db = Database(tmp_path / "asuna.db")
    await apply_migrations(db)
    sobre = MemoryEnvelopeCrypto(CRYPTO)
    ids = []
    for content in ("me gusta el jazz del sabado", "la tienda de discos de la esquina"):
        mid = uuid.uuid4().hex
        env = MemoryEnvelope(memory_id=mid, owner_id="max", memory_class=MemoryClass.PREFERENCE,
                             sensitivity=Sensitivity.EVERYDAY,
                             provenance_kind=ProvenanceKind.EXPLICIT_REQUEST,
                             provenance_at=BASE.date().isoformat(), content=content)
        row = MemoryRow(id=mid, owner_id="max", status="active", **{"class": "preference"},
                        sensitivity="everyday", content_ciphertext=sobre.seal(env),
                        canonical_hmac=DIGEST.digest(DOMAIN_CANONICAL, "max", "preference",
                                                     canonicalize(content)),
                        category_general=CategoryGeneral.COTIDIANO.value, created_at=BASE,
                        updated_at=BASE, confirmed_at=BASE, row_version=1,
                        idempotency_key=f"mem:max:{mid}")
        await MemoriesRepo(db).insert_proposal(
            row, tuple(DIGEST.digest(DOMAIN_SEARCH, "max", "", t) for t in extract_terms(content)))
        ids.append(mid)
    svc = MemoryLinkService(MemoryLinksRepo(db), MemoriesRepo(db), ProposalReservationsRepo(db),
                            CRYPTO, DIGEST, owner_id="max", clock=lambda: BASE,
                            max_proposals_per_hour=100)
    return db, svc, ids[0], ids[1]


async def enlace_activo(db: Database, a: str, b: str) -> str:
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


def carga_autoenlazada(link_id: str, a: str) -> bytes:
    """Carga SELLADA con la clave correcta pero con a_id == b_id: solo puede
    existir por alteración del almacenamiento con acceso a la clave."""
    falsa = MemoryLinkEnvelope(link_id=link_id, owner_id="max", a_id=a, b_id=a, a_version=1,
                               b_version=1, provenance_at=BASE.date().isoformat())
    return CRYPTO.encrypt(falsa.model_dump_json().encode("utf-8"))


class TestConjuntoDeErroresCerrado:
    async def test_listar_un_enlace_con_carga_autoenlazada_no_revienta(self, tmp_path: Path) -> None:
        db, svc, a, b = await preparar(tmp_path)
        try:
            lid = await enlace_activo(db, a, b)
            carga = carga_autoenlazada(lid, a)
            await db.execute("UPDATE memory_links SET payload_ciphertext = ? WHERE id = ?", (carga, lid))
            pagina = await svc.list()
            assert [v.motivo for v in pagina.views] == ["carga_discordante"]
            assert [v.vigente for v in pagina.views] == [False]
            fila = await db.fetch_one("SELECT payload_ciphertext FROM memory_links WHERE id = ?", (lid,))
            assert fila["payload_ciphertext"] == carga  # sin reparar
        finally:
            await db.close()

    async def test_confirmar_una_propuesta_con_carga_autoenlazada_no_revienta(self, tmp_path: Path) -> None:
        db, svc, a, b = await preparar(tmp_path)
        try:
            out = await svc.propose("s1", a, b)
            await db.execute("UPDATE memory_links SET payload_ciphertext = ? WHERE id = ?",
                             (carga_autoenlazada(out.link_id, a), out.link_id))
            r = await svc.confirm("s1")
            assert r.kind == "discordant" and r.evidence is None
            fila = await db.fetch_one("SELECT status FROM memory_links WHERE id = ?", (out.link_id,))
            assert fila["status"] == "proposed"  # no se consume ni se activa
            assert await svc.reject("s1") is True  # el rechazo explícito sigue
        finally:
            await db.close()
