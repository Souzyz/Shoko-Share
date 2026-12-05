"""M2-B1 · migración `0015_memory_links` y repositorio `MemoryLinksRepo`.

Aceptación fijada antes del producto. Datos ficticios, clave efímera, bases
desechables. Las cargas cifradas de estas pruebas son bytes opacos: el
repositorio nunca descifra.
"""

from __future__ import annotations

import shutil
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from asuna.core.memory.canonicalize import canonicalize, extract_terms
from asuna.core.memory.envelope import MemoryEnvelopeCrypto
from asuna.core.memory.models import (
    CategoryGeneral,
    MemoryClass,
    MemoryEnvelope,
    ProvenanceKind,
    Sensitivity,
)
from asuna.security.crypto import FieldCrypto
from asuna.security.keyed_digest import (
    DOMAIN_CANONICAL,
    DOMAIN_LINK_ENDPOINT,
    DOMAIN_SEARCH,
    KeyedDigest,
)
from asuna.security.secrets import generate_master_key
from asuna.storage.db import Database
from asuna.storage.migrations_runner import PACKAGED_MIGRATIONS_DIR, apply_migrations
from asuna.storage.repos.memories import MemoriesRepo, MemoryRow
from asuna.storage.repos.memory_links import (
    LinkKeyset,
    MemoryLinkRow,
    MemoryLinksRepo,
    canonical_pair,
    delete_links_by_endpoint_on_conn,
    sql_links_of,
)
from asuna.storage.repos.proposal_reservations import ProposalReservationsRepo
from migraciones_esperadas import MIGRACIONES_PUBLICADAS

NOW = datetime(2026, 7, 22, 16, 0, 0, tzinfo=timezone.utc)
KEY = generate_master_key().encode("ascii")
CRYPTO = FieldCrypto(KEY)
DIGEST = KeyedDigest(KEY)
SOBRE = MemoryEnvelopeCrypto(CRYPTO)


def endpoint(memory_id: str, owner: str = "max") -> bytes:
    return DIGEST.digest(DOMAIN_LINK_ENDPOINT, owner, "enlace", memory_id)


async def make_db(tmp_path: Path) -> Database:
    db = Database(tmp_path / "asuna.db")
    await apply_migrations(db)
    return db


async def recuerdo(db: Database, content: str, *, owner: str = "max",
                   sensitivity: Sensitivity = Sensitivity.EVERYDAY,
                   category: CategoryGeneral = CategoryGeneral.COTIDIANO,
                   at: datetime = NOW) -> str:
    mid = uuid.uuid4().hex
    clase = MemoryClass.PREFERENCE
    env = MemoryEnvelope(memory_id=mid, owner_id=owner, memory_class=clase, sensitivity=sensitivity,
                         provenance_kind=ProvenanceKind.EXPLICIT_REQUEST,
                         provenance_at=at.date().isoformat(), content=content)
    row = MemoryRow(id=mid, owner_id=owner, status="active", **{"class": clase.value},
                    sensitivity=sensitivity.value, content_ciphertext=SOBRE.seal(env),
                    canonical_hmac=DIGEST.digest(DOMAIN_CANONICAL, owner, clase.value, canonicalize(content)),
                    category_general=category.value, created_at=at, updated_at=at, confirmed_at=at,
                    row_version=1, idempotency_key=f"mem:{owner}:{mid}")
    terms = tuple(DIGEST.digest(DOMAIN_SEARCH, owner, "", t) for t in extract_terms(content))
    await MemoriesRepo(db).insert_proposal(row, terms)
    return mid


def fila_enlace(a: str, b: str, *, status: str = "proposed", session: str | None = "s1",
                at: datetime = NOW, owner: str = "max", payload: bytes = b"opaco") -> MemoryLinkRow:
    low, high = canonical_pair(endpoint(a, owner), endpoint(b, owner))
    return MemoryLinkRow(
        id=uuid.uuid4().hex, owner_id=owner, status=status, endpoint_low=low, endpoint_high=high,
        payload_ciphertext=payload, created_at=at, updated_at=at,
        expires_at=None if status == "active" else at + timedelta(minutes=10),
        session_id=None if status == "active" else session, row_version=0,
    )


async def activo(repo: MemoryLinksRepo, a: str, b: str, *, at: datetime = NOW) -> str:
    """Enlace ACTIVO directo por el repositorio (sin servicio): para las
    pruebas de búsqueda, listado y olvido."""
    row = fila_enlace(a, b, status="active", at=at)
    await repo.insert(row)
    return row.id


# --- migración ----------------------------------------------------------------


class TestMigracion:
    async def test_sobre_una_base_previa_ficticia(self, tmp_path: Path) -> None:
        """Base creada SOLO con las migraciones hasta 0014, con recuerdos y una
        reserva viva; después se aplican todas: los datos siguen y la tabla y
        los índices nuevos existen. Reaplicar es idempotente."""
        previas = tmp_path / "hasta_0014"
        previas.mkdir()
        for p in sorted(PACKAGED_MIGRATIONS_DIR.glob("*.sql")):
            if int(p.name[:4]) <= 14:
                shutil.copy(p, previas / p.name)
        db = Database(tmp_path / "asuna.db")
        try:
            aplicadas = await apply_migrations(db, migrations_dir=previas)
            assert aplicadas and aplicadas[-1].startswith("0014")
            m1 = await recuerdo(db, "café sin azúcar")
            m2 = await recuerdo(db, "vivo en Reforma", sensitivity=Sensitivity.PRIVATE,
                                category=CategoryGeneral.UBICACION)
            assert await ProposalReservationsRepo(db).reserve(
                "max", "s1", "memory", "ref", NOW, NOW + timedelta(minutes=10), lambda conn: None)
            assert await db.fetch_one("SELECT name FROM sqlite_master WHERE name='memory_links'") is None

            nuevas = await apply_migrations(db)
            # Todo lo posterior a 0014, en el orden del historial publicado.
            assert nuevas == MIGRACIONES_PUBLICADAS[14:]
            assert await apply_migrations(db) == []
            nombres = {r["name"] for r in await db.fetch_all(
                "SELECT name FROM sqlite_master WHERE tbl_name = 'memory_links'")}
            assert "memory_links" in nombres
            assert {"idx_memory_links_low", "idx_memory_links_high",
                    "idx_memory_links_active_pair"} <= nombres
            filas = await db.fetch_all("SELECT id, content_ciphertext FROM memories ORDER BY id")
            assert {r["id"] for r in filas} == {m1, m2}
            assert all(len(r["content_ciphertext"]) > 0 for r in filas)
            assert await ProposalReservationsRepo(db).active_domain("max", "s1", NOW) == "memory"
        finally:
            await db.close()

    async def test_restricciones_del_esquema(self, tmp_path: Path) -> None:
        db = await make_db(tmp_path)
        try:
            repo = MemoryLinksRepo(db)
            a, b = await recuerdo(db, "a"), await recuerdo(db, "b")
            # Par canónico: menor < mayor, y el CHECK impide menor == mayor.
            low, high = canonical_pair(endpoint(a), endpoint(b))
            assert low < high
            with pytest.raises(sqlite3.IntegrityError):
                await db.execute(
                    "INSERT INTO memory_links (id, owner_id, status, endpoint_low, endpoint_high,"
                    " payload_ciphertext, created_at, updated_at, row_version)"
                    " VALUES ('x', 'max', 'active', ?, ?, x'00', '2026', '2026', 0)", (low, low))
            # Unicidad del par ACTIVO en la base, en las dos orientaciones.
            await activo(repo, a, b)
            with pytest.raises(sqlite3.IntegrityError):
                await repo.insert(fila_enlace(b, a, status="active"))
            # Dos PROPUESTAS del mismo par sí pueden coexistir (sesiones distintas).
            await repo.insert(fila_enlace(a, b, session="s2"))
            await repo.insert(fila_enlace(b, a, session="s3"))
        finally:
            await db.close()


# --- búsqueda por extremo -----------------------------------------------------


class TestBusquedaPorExtremo:
    async def test_limite_en_sql_orden_total_y_conteo(self, tmp_path: Path) -> None:
        db = await make_db(tmp_path)
        try:
            repo = MemoryLinksRepo(db)
            x = await recuerdo(db, "hub")
            otros = [await recuerdo(db, f"v{i}") for i in range(12)]
            ids = [await activo(repo, x, o, at=NOW + timedelta(minutes=i)) for i, o in enumerate(otros)]
            todas = await repo.links_of("max", endpoint(x))
            assert [r.id for r in todas] == list(reversed(ids))  # updated_at DESC
            ocho = await repo.links_of("max", endpoint(x), limit=8)
            assert [r.id for r in ocho] == list(reversed(ids))[:8]
            assert await repo.count_links_of("max", endpoint(x)) == 12
            assert await repo.count_links_of("max", endpoint(otros[0])) == 1
            assert await repo.links_of("ana", endpoint(x, "ana")) == []
        finally:
            await db.close()

    async def test_el_plan_usa_los_dos_indices_y_no_recorre(self, tmp_path: Path) -> None:
        db = await make_db(tmp_path)
        try:
            d = endpoint("cualquiera")

            def plan(conn: sqlite3.Connection) -> list[str]:
                filas = conn.execute("EXPLAIN QUERY PLAN " + sql_links_of(limited=True),
                                     ("max", d, "max", d, 8)).fetchall()
                return [" ".join(str(x) for x in f) for f in filas]

            lineas = await db.run(plan)
            assert any("idx_memory_links_low" in l and "endpoint_low=?" in l for l in lineas), lineas
            assert any("idx_memory_links_high" in l and "endpoint_high=?" in l for l in lineas), lineas
            assert not any("SCAN memory_links" in l for l in lineas), lineas
        finally:
            await db.close()

    async def test_ids_en_empate_deciden_el_orden(self, tmp_path: Path) -> None:
        db = await make_db(tmp_path)
        try:
            repo = MemoryLinksRepo(db)
            x = await recuerdo(db, "hub")
            ids = sorted([await activo(repo, x, await recuerdo(db, f"v{i}")) for i in range(5)])
            assert [r.id for r in await repo.links_of("max", endpoint(x))] == ids
        finally:
            await db.close()


# --- activación, listado y borrado -------------------------------------------


class TestActivacionYListado:
    async def test_activar_exige_version_y_estado(self, tmp_path: Path) -> None:
        db = await make_db(tmp_path)
        try:
            repo = MemoryLinksRepo(db)
            a, b = await recuerdo(db, "a"), await recuerdo(db, "b")
            row = fila_enlace(a, b)
            await repo.insert(row)
            pair = (row.endpoint_low, row.endpoint_high)
            comun = dict(a_id=a, a_version=1, b_id=b, b_version=1, pair=pair,
                         expected_payload=b"opaco", now=NOW,
                         ledger_expires=NOW + timedelta(minutes=10))
            assert await repo.activate("max", "s1", row.id, 99, **comun) == "no_proposal"
            assert await repo.activate("max", "otra", row.id, 0, **comun) == "no_proposal"
            assert await repo.activate("max", "s1", row.id, 0, **{**comun, "a_version": 2}) == "endpoint_changed"
            # El fallo anterior borró la propuesta: sin efectos parciales.
            assert await repo.get("max", row.id) is None
            row2 = fila_enlace(a, b)
            await repo.insert(row2)
            assert await repo.activate("max", "s1", row2.id, 0, **comun) == "activated"
            activa = await repo.get("max", row2.id)
            assert activa.status == "active" and activa.row_version == 1 and activa.session_id is None
            # Un par ya activo: la siguiente propuesta del mismo par no se activa y desaparece.
            row3 = fila_enlace(b, a, session="s9")
            await repo.insert(row3)
            assert await repo.activate("max", "s9", row3.id, 0, **comun) == "already_exists"
            assert await repo.get("max", row3.id) is None
        finally:
            await db.close()

    async def test_activar_rechaza_expirada_desaparecido_y_par_alterado(self, tmp_path: Path) -> None:
        db = await make_db(tmp_path)
        try:
            repo = MemoryLinksRepo(db)
            a, b, c = await recuerdo(db, "a"), await recuerdo(db, "b"), await recuerdo(db, "c")
            row = fila_enlace(a, b)
            await repo.insert(row)
            pair = (row.endpoint_low, row.endpoint_high)
            tarde = NOW + timedelta(minutes=11)
            assert await repo.activate("max", "s1", row.id, 0, a_id=a, a_version=1, b_id=b,
                                       b_version=1, pair=pair, expected_payload=b"opaco",
                                       now=tarde,
                                       ledger_expires=tarde) == "expired"
            assert await repo.get("max", row.id) is None
            row = fila_enlace(a, b)
            await repo.insert(row)
            otro_par = canonical_pair(endpoint(a), endpoint(c))
            assert await repo.activate("max", "s1", row.id, 0, a_id=a, a_version=1, b_id=b,
                                       b_version=1, pair=otro_par, expected_payload=b"opaco",
                                       now=NOW,
                                       ledger_expires=NOW) == "pair_mismatch"
            assert (await repo.get("max", row.id)).status == "proposed"  # sin tocar
            await db.execute("DELETE FROM memories WHERE id = ?", (b,))
            assert await repo.activate("max", "s1", row.id, 0, a_id=a, a_version=1, b_id=b,
                                       b_version=1, pair=pair, expected_payload=b"opaco",
                                       now=NOW,
                                       ledger_expires=NOW) == "endpoint_gone"
            assert await repo.get("max", row.id) is None
        finally:
            await db.close()

    async def test_listado_acotado_con_orden_estable_y_cursor(self, tmp_path: Path) -> None:
        db = await make_db(tmp_path)
        try:
            repo = MemoryLinksRepo(db)
            ms = [await recuerdo(db, f"m{i}") for i in range(7)]
            ids = [await activo(repo, ms[i], ms[i + 1], at=NOW + timedelta(minutes=i)) for i in range(6)]
            pagina, siguiente = await repo.list_active_page("max", limit=4)
            assert [r.id for r in pagina] == list(reversed(ids))[:4]
            assert isinstance(siguiente, LinkKeyset)
            resto, fin = await repo.list_active_page("max", limit=4, after=siguiente)
            assert [r.id for r in resto] == list(reversed(ids))[4:]
            assert fin is None
            assert (await repo.list_active_page("ana", limit=4))[0] == []
        finally:
            await db.close()

    async def test_borrar_un_enlace_exige_version(self, tmp_path: Path) -> None:
        db = await make_db(tmp_path)
        try:
            repo = MemoryLinksRepo(db)
            a, b = await recuerdo(db, "a"), await recuerdo(db, "b")
            lid = await activo(repo, a, b)
            assert await repo.delete_active("max", lid, expected_version=5) is False
            assert await repo.get("max", lid) is not None
            assert await repo.delete_active("max", lid, expected_version=0) is True
            assert await repo.get("max", lid) is None
        finally:
            await db.close()


# --- olvido: cascada en la transacción de memories -----------------------------


class TestOlvidoRetiraEnlaces:
    async def test_olvido_individual(self, tmp_path: Path) -> None:
        db = await make_db(tmp_path)
        try:
            repo, memorias = MemoryLinksRepo(db), MemoriesRepo(db)
            x, y, z, w = [await recuerdo(db, t) for t in ("x", "y", "z", "w")]
            await activo(repo, x, y)
            await activo(repo, z, x)
            ajeno = await activo(repo, w, y)
            assert await memorias.forget_one("max", x, "cotidiano", NOW, expected_version=1,
                                             link_endpoint=endpoint(x)) is True
            assert await repo.links_of("max", endpoint(x)) == []
            assert [r["id"] for r in await db.fetch_all("SELECT id FROM memory_links")] == [ajeno]
            assert (await db.fetch_one("SELECT COUNT(*) AS n FROM memory_forget_audit"))["n"] == 1
        finally:
            await db.close()

    async def test_olvido_colectivo_por_categoria(self, tmp_path: Path) -> None:
        db = await make_db(tmp_path)
        try:
            repo, memorias = MemoryLinksRepo(db), MemoriesRepo(db)
            p1 = await recuerdo(db, "p1", category=CategoryGeneral.PERSONAS, sensitivity=Sensitivity.PERSONAL)
            p2 = await recuerdo(db, "p2", category=CategoryGeneral.PERSONAS, sensitivity=Sensitivity.PERSONAL)
            c1, c2 = await recuerdo(db, "c1"), await recuerdo(db, "c2")
            await activo(repo, p1, c1)
            await activo(repo, p2, c2)
            queda = await activo(repo, c1, c2)
            n = await memorias.forget_where("max", NOW, "category_forgotten",
                                            category_general="personas", audit_category="personas",
                                            link_endpoint_of=lambda mid: endpoint(mid))
            assert n == 2
            assert [r["id"] for r in await db.fetch_all("SELECT id FROM memory_links")] == [queda]
        finally:
            await db.close()

    async def test_un_fallo_deshace_recuerdo_enlaces_y_stub(self, tmp_path: Path, monkeypatch) -> None:
        db = await make_db(tmp_path)
        try:
            repo, memorias = MemoryLinksRepo(db), MemoriesRepo(db)
            x, y = await recuerdo(db, "x"), await recuerdo(db, "y")
            lid = await activo(repo, x, y)

            def boom(*_: object, **__: object) -> None:
                raise RuntimeError("fallo simulado en el corte")

            monkeypatch.setattr("asuna.storage.repos.memories.advance_cutoff_on_conn", boom)
            with pytest.raises(RuntimeError, match="fallo simulado"):
                await memorias.forget_one("max", x, "cotidiano", NOW, expected_version=1,
                                          link_endpoint=endpoint(x))
            assert await memorias.get("max", x) is not None
            assert await repo.get("max", lid) is not None
            assert (await db.fetch_one("SELECT COUNT(*) AS n FROM memory_forget_audit"))["n"] == 0
        finally:
            await db.close()

    async def test_el_helper_borra_por_extremo_en_ambas_columnas(self, tmp_path: Path) -> None:
        db = await make_db(tmp_path)
        try:
            repo = MemoryLinksRepo(db)
            x, y, z = [await recuerdo(db, t) for t in ("x", "y", "z")]
            await activo(repo, x, y)
            await activo(repo, z, x)
            n = await db.run(lambda conn: delete_links_by_endpoint_on_conn(conn, "max", endpoint(x)))
            assert n == 2
            assert await db.run(lambda conn: delete_links_by_endpoint_on_conn(conn, "ana", endpoint(x, "ana"))) == 0
        finally:
            await db.close()
