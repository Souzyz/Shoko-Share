"""M2-C · aceptación: recuerdos relacionados por UN salto desde los directos.

Funcionalidad NUEVA. Sobre el padre estas pruebas no pueden ejecutarse
porque la API no existe: eso es aceptación, no una regresión de conducta.
Las regresiones demostradas contra el padre y los controles de
conservación viven en `test_memoria_m2c_regresiones.py` y
`test_memoria_m2c_controles.py`.

Todo con SQLite, repositorios, sobres y cargas cifradas REALES, clave
efímera, datos ficticios y bases desechables. Las compuertas de
intercalación son deterministas: envoltorios que ejecutan la otra operación
en el punto exacto, sin esperas.

Una relación expresa una asociación confirmada por el usuario. Estas pruebas no
afirman causalidad, equivalencia ni vigencia del contenido relacionado.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from asuna.core.context_assembler import (
    REFERENCE_DATA_OPEN,
    select_memory_block,
)
from asuna.core.conversation import ConversationService
from asuna.core.memory.canonicalize import canonicalize, extract_terms
from asuna.core.memory.capability import MemoryCapability
from asuna.core.memory.envelope import MemoryEnvelopeCrypto
from asuna.core.memory.links import MemoryLinkService, link_endpoint_digest
from asuna.core.memory.models import (
    AccessIntent,
    CategoryGeneral,
    LinkKind,
    MemoryAccessContext,
    MemoryClass,
    MemoryEnvelope,
    MemoryLinkEnvelope,
    ProvenanceKind,
    RelatedMemory,
    RelatedVia,
    RetrievedMemory,
    Sensitivity,
)
from asuna.core.memory.retrieval import RELATED_LINKS_PER_DIRECT, MemoryRetrievalService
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
from asuna.storage.repos import memory_link_expansion
from asuna.storage.repos.context_cutoff import ContextCutoffRepo
from asuna.storage.repos.memories import MemoriesRepo, MemoryRow
from asuna.storage.repos.memory_exclusions import MemoryExclusionsRepo
from asuna.storage.repos.memory_link_expansion import LinkExpansionReader
from asuna.storage.repos.memory_links import MemoryLinkRow, MemoryLinksRepo, canonical_pair
from asuna.storage.repos.memory_records import MemoryRecordsRepo
from asuna.storage.repos.memory_selections import MemorySelectionsRepo
from asuna.storage.repos.proposal_reservations import ProposalReservationsRepo
from asuna.storage.repos.session_state import SessionStateRepo

BASE = datetime(2026, 7, 22, 16, 0, 0, tzinfo=timezone.utc)
KEY = generate_master_key().encode("ascii")
DIGEST = KeyedDigest(KEY)

PERSONA_FILES = {
    "principios.md": "# Principios\nSoy Shoko.",
    "comunicacion.md": "# Comunicación\nClara.",
    "preferencias.yaml": "idioma:\n  principal: es-MX\n",
    "limites.md": "# Límites\nNo invento.",
}

AMBIENTE = AccessIntent.AMBIENT


class Clock:
    def __init__(self, m: datetime) -> None:
        self.m = m

    def __call__(self) -> datetime:
        return self.m


class Descifrados:
    """Envuelve `decrypt` de UNA instancia de FieldCrypto (la que comparten
    recuperación, servicio de enlaces y memoria en el arnés) y clasifica lo
    descifrado por el campo del documento en claro. No guarda contenido."""

    def __init__(self, crypto: FieldCrypto) -> None:
        self.recuerdos: list[str] = []
        self.cargas = 0
        self.fallidos = 0
        original = crypto.decrypt

        def decrypt(token):  # noqa: ANN001, ANN202
            try:
                raw = original(token)
            except Exception:
                self.fallidos += 1
                raise
            doc = json.loads(raw)
            if doc.get("field") == "memory_link_v1":
                self.cargas += 1
            else:
                self.recuerdos.append(doc.get("memory_id"))
            return raw

        crypto.decrypt = decrypt  # type: ignore[method-assign]

    def reiniciar(self) -> None:
        self.recuerdos.clear()
        self.cargas = 0
        self.fallidos = 0


class Traza:
    """Sentencias y filas devueltas, contadas EN LA CONEXIÓN (hilo de la base):
    ve también lo que corre dentro de una sola llamada `db.run`."""

    def __init__(self) -> None:
        self.sentencias: list[list] = []

    async def instalar(self, db: Database) -> None:
        def fn(conn: sqlite3.Connection) -> None:
            conn.set_trace_callback(self._traza)
            conn.row_factory = self._fila

        await db.run(fn)

    async def retirar(self, db: Database) -> None:
        def fn(conn: sqlite3.Connection) -> None:
            conn.set_trace_callback(None)
            conn.row_factory = sqlite3.Row

        await db.run(fn)

    def _traza(self, sql: str) -> None:
        self.sentencias.append([sql, 0])

    def _fila(self, cur: sqlite3.Cursor, row: tuple) -> sqlite3.Row:
        if self.sentencias:
            self.sentencias[-1][1] += 1
        return sqlite3.Row(cur, row)

    def de_enlaces(self) -> list[list]:
        return [s for s in self.sentencias if "memory_links" in s[0]]


class Arnes:
    def __init__(self, tmp_path: Path, *, max_retrieved: int = 6, max_chars: int = 1500,
                 con_lector: bool = True, nombre: str = "asuna.db") -> None:
        self.path = tmp_path / nombre
        self.db = Database(self.path)
        self.crypto = FieldCrypto(KEY)
        self.sobre = MemoryEnvelopeCrypto(self.crypto)
        self.clock = Clock(BASE)
        self.memorias = MemoryService(
            MemoriesRepo(self.db), MemoryExclusionsRepo(self.db), ProposalReservationsRepo(self.db),
            self.crypto, DIGEST, owner_id="max", selections=MemorySelectionsRepo(self.db),
            clock=self.clock, max_proposals_per_hour=100)
        self.enlaces = MemoryLinkService(
            MemoryLinksRepo(self.db), MemoriesRepo(self.db), ProposalReservationsRepo(self.db),
            self.crypto, DIGEST, owner_id="max", clock=self.clock, max_proposals_per_hour=100)
        self.lector = LinkExpansionReader(self.db) if con_lector else None
        self.recuperacion = MemoryRetrievalService(
            MemoriesRepo(self.db), self.crypto, DIGEST, max_retrieved=max_retrieved,
            max_retrieval_chars=max_chars, links=self.lector)
        self.descifrados = Descifrados(self.crypto)

    async def __aenter__(self) -> "Arnes":
        await apply_migrations(self.db)
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.db.close()

    async def recuerdo(
        self, content: str, *, sensitivity: Sensitivity = Sensitivity.EVERYDAY,
        category: CategoryGeneral = CategoryGeneral.COTIDIANO,
        clase: MemoryClass = MemoryClass.PREFERENCE,
        provenance: ProvenanceKind = ProvenanceKind.EXPLICIT_REQUEST,
        minutos: int = 0, owner: str = "max", memory_id: str | None = None,
    ) -> str:
        """Recuerdo ACTIVO con sobre y términos reales (lo que deja
        `MemoryService` tras proponer y confirmar), con fecha determinista."""
        memory_id = memory_id or uuid.uuid4().hex
        at = BASE + timedelta(minutes=minutos)
        envelope = MemoryEnvelope(
            memory_id=memory_id, owner_id=owner, memory_class=clase, sensitivity=sensitivity,
            provenance_kind=provenance, provenance_at=at.date().isoformat(), content=content)
        row = MemoryRow(
            id=memory_id, owner_id=owner, status="active", **{"class": clase.value},
            sensitivity=sensitivity.value, content_ciphertext=self.sobre.seal(envelope),
            canonical_hmac=DIGEST.digest(DOMAIN_CANONICAL, owner, clase.value, canonicalize(content)),
            category_general=category.value, created_at=at, updated_at=at, confirmed_at=at,
            row_version=1, idempotency_key=f"mem:{owner}:{memory_id}")
        terms = tuple(DIGEST.digest(DOMAIN_SEARCH, owner, "", t) for t in extract_terms(content))
        await MemoriesRepo(self.db).insert_proposal(row, terms)
        return memory_id

    async def version(self, memory_id: str) -> int:
        fila = await self.db.fetch_one("SELECT row_version FROM memories WHERE id = ?", (memory_id,))
        return int(fila["row_version"])

    async def enlace(
        self, a: str, b: str, *, minutos: int = 0, owner: str = "max",
        payload_owner: str | None = None, a_version: int | None = None,
        b_version: int | None = None, link_id: str | None = None,
    ) -> str:
        """Enlace ACTIVO con carga sellada real (lo que deja confirmar por la
        CLI), con recencia e id deterministas."""
        link_id = link_id or uuid.uuid4().hex
        envelope = MemoryLinkEnvelope(
            link_id=link_id, owner_id=payload_owner or owner, a_id=a, b_id=b,
            a_version=await self.version(a) if a_version is None else a_version,
            b_version=await self.version(b) if b_version is None else b_version,
            provenance_at=BASE.date().isoformat())
        low, high = canonical_pair(link_endpoint_digest(DIGEST, owner, a),
                                   link_endpoint_digest(DIGEST, owner, b))
        at = BASE + timedelta(minutes=minutos)
        await MemoryLinksRepo(self.db).insert(MemoryLinkRow(
            id=link_id, owner_id=owner, status="active", endpoint_low=low, endpoint_high=high,
            payload_ciphertext=self.crypto.encrypt(envelope.model_dump_json().encode("utf-8")),
            created_at=at, updated_at=at, expires_at=None, session_id=None, row_version=1))
        return link_id

    async def enlazar_por_servicio(self, a: str, b: str, session: str = "sl") -> str:
        out = await self.enlaces.propose(session, a, b)
        assert (await self.enlaces.confirm(session)).kind == "activated"
        return out.link_id

    async def corregir(self, memory_id: str, nuevo: str, session: str = "sc") -> None:
        await self.memorias.propose_correction(session, memory_id, nuevo)
        r = await self.memorias.confirm(session)
        if r.kind == "reinforced_needed":
            await self.memorias.confirm(session)

    async def recuperar(self, query: str, *, intent: AccessIntent = AMBIENTE,
                        category: CategoryGeneral | None = None) -> tuple:
        return await self.recuperacion.retrieve(
            MemoryAccessContext(owner_id="max", access_intent=intent, requested_category=category),
            query)

    async def carga(self, link_id: str) -> tuple[bytes, int]:
        fila = await self.db.fetch_one(
            "SELECT payload_ciphertext, row_version FROM memory_links WHERE id = ?", (link_id,))
        return fila["payload_ciphertext"], int(fila["row_version"])


def ids(recuerdos: tuple) -> list[str]:
    return [m.memory_id for m in recuerdos]


def via(m: object) -> str | None:
    return getattr(getattr(m, "via", None), "direct_id", None)


def tras(objeto: object, metodo: str, accion) -> None:  # noqa: ANN001
    """Compuerta: la otra operación termina justo DESPUÉS de `metodo`."""
    original = getattr(objeto, metodo)

    async def compuerta(*args: object, **kwargs: object):  # noqa: ANN202
        resultado = await original(*args, **kwargs)
        await accion()
        return resultado

    setattr(objeto, metodo, compuerta)


# ---------------------------------------------------------------------------
# 1 · Un salto desde los directos
# ---------------------------------------------------------------------------


class TestUnSalto:
    @pytest.mark.parametrize("procedencia, etiqueta", [
        (ProvenanceKind.LLM_SUGGESTED, "sugerido_por_el_modelo_y_confirmado_por_max"),
        (ProvenanceKind.CORRECTION, "correccion_de_max"),
    ])
    async def test_el_directo_trae_a_su_relacionado_con_su_fecha_y_origen(
        self, tmp_path: Path, procedencia: ProvenanceKind, etiqueta: str
    ) -> None:
        async with Arnes(tmp_path) as h:
            a = await h.recuerdo("me gusta el jazz del sabado")
            # Dado de alta TRES DÍAS antes que el enlace (cuya procedencia es
            # «petición explícita» con la fecha de BASE): así una confusión
            # entre la fecha/procedencia del enlace y las del recuerdo se ve.
            b = await h.recuerdo("la tienda de discos de la esquina", minutos=-3 * 24 * 60,
                                 provenance=procedencia, clase=MemoryClass.PRACTICAL_FACT)
            await h.enlace(a, b)
            got = await h.recuperar("jazz")
            assert ids(got) == [a, b]
            assert type(got[0]) is RetrievedMemory and via(got[0]) is None
            relacionado = got[1]
            assert isinstance(relacionado, RelatedMemory)
            assert relacionado.via == RelatedVia(kind=LinkKind.RELACIONADO_CON, direct_id=a)
            assert relacionado.date == "2026-07-19"
            assert relacionado.provenance_kind is procedencia
            assert relacionado.memory_class is MemoryClass.PRACTICAL_FACT
            assert relacionado.content == "la tienda de discos de la esquina"
            assert repr(relacionado) == (
                f"RelatedMemory(memory_id={b!r}, class=practical_fact, sensitivity=everyday, "
                f"via=relacionado_con:{a})")
            bloque = select_memory_block(got, 1500).text
            assert (f"[recuerdo] id={b} via=relacionado_con:{a} clase=practical_fact "
                    f"fecha=2026-07-19 origen={etiqueta}\n") in bloque

    async def test_no_hay_segundo_salto(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a = await h.recuerdo("me gusta el jazz del sabado")
            b = await h.recuerdo("la tienda de discos de la esquina")
            c = await h.recuerdo("el dueno se llama Ramiro")
            await h.enlace(a, b)
            await h.enlace(b, c)
            got = await h.recuperar("jazz")
            assert ids(got) == [a, b]
            assert c not in h.descifrados.recuerdos  # ni siquiera se descifra

    async def test_un_ciclo_no_repite_ni_recorre(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a = await h.recuerdo("me gusta el jazz del sabado")
            b = await h.recuerdo("la tienda de discos de la esquina")
            c = await h.recuerdo("el dueno se llama Ramiro")
            await h.enlace(a, b, minutos=1)
            await h.enlace(b, c, minutos=2)
            await h.enlace(c, a, minutos=3)
            got = await h.recuperar("jazz")
            # Desde A: C (enlace más reciente) y B; B↔C no se sigue.
            assert ids(got) == [a, c, b]
            assert [via(m) for m in got] == [None, a, a]

    async def test_un_directo_no_entra_como_relacionado(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a = await h.recuerdo("me gusta el jazz del sabado", minutos=2)
            b = await h.recuerdo("el jazz de los domingos", minutos=1)
            await h.enlace(a, b)
            got = await h.recuperar("jazz")
            assert ids(got) == [a, b]
            assert all(type(m) is RetrievedMemory for m in got)

    async def test_alcanzado_desde_varios_directos_entra_una_vez_con_el_primero(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            d1 = await h.recuerdo("el jazz del sabado", minutos=3)
            d2 = await h.recuerdo("el jazz del domingo", minutos=2)
            x = await h.recuerdo("la tienda de discos de la esquina")
            await h.enlace(d2, x, minutos=9)  # más reciente, pero de un directo posterior
            await h.enlace(d1, x, minutos=1)
            got = await h.recuperar("jazz")
            assert ids(got) == [d1, d2, x]
            assert via(got[2]) == d1

    async def test_orden_por_posicion_del_directo_recencia_e_id(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path, max_retrieved=10) as h:
            d1 = await h.recuerdo("el jazz del sabado", minutos=3)
            d2 = await h.recuerdo("el jazz del domingo", minutos=2)
            r_viejo = await h.recuerdo("la tienda de discos")
            r_nuevo = await h.recuerdo("el vinilo rayado")
            r_d2 = await h.recuerdo("la radio del coche")
            e1 = await h.recuerdo("la tornamesa heredada")
            e2 = await h.recuerdo("los audifonos rotos")
            await h.enlace(d1, r_viejo, minutos=1)
            await h.enlace(d1, r_nuevo, minutos=5)
            await h.enlace(d2, r_d2, minutos=50)  # el más reciente de todos
            # Empate de recencia: decide el id del ENLACE, ascendente.
            l1 = await h.enlace(d1, e1, minutos=3, link_id="0" * 31 + "2")
            l2 = await h.enlace(d1, e2, minutos=3, link_id="0" * 31 + "1")
            assert l2 < l1
            got = await h.recuperar("jazz")
            assert ids(got) == [d1, d2, r_nuevo, e2, e1, r_viejo, r_d2]

    async def test_como_mucho_ocho_enlaces_por_directo_con_limit_en_sql(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path, max_retrieved=20, max_chars=10_000) as h:
            a = await h.recuerdo("me gusta el jazz del sabado")
            vecinos = []
            for i in range(12):
                v = await h.recuerdo(f"vecino numero {i} sin coincidencia")
                await h.enlace(a, v, minutos=i)
                vecinos.append(v)
            traza = Traza()
            await traza.instalar(h.db)
            got = await h.recuperar("jazz")
            await traza.retirar(h.db)
            assert RELATED_LINKS_PER_DIRECT == 8
            # Los 8 enlaces más recientes, aunque queda cupo para más.
            assert ids(got) == [a] + list(reversed(vecinos))[:8]
            descubrimiento = [s for s in traza.de_enlaces() if "UNION" in s[0]]
            assert len(descubrimiento) == 1
            assert "LIMIT 8" in descubrimiento[0][0]
            assert descubrimiento[0][1] == 8  # lo que SQL DEVOLVIÓ, no una lista recortada


# ---------------------------------------------------------------------------
# 2 · Cupo y presupuesto compartidos
# ---------------------------------------------------------------------------


class TestCupoYPresupuesto:
    async def _llamadas(self, h: Arnes) -> list[str]:
        llamadas: list[str] = []
        for metodo in ("discover", "snapshot"):
            original = getattr(h.lector, metodo)

            def envolver(original=original, metodo=metodo):  # noqa: ANN001, ANN202
                async def f(*a: object, **k: object):  # noqa: ANN202
                    llamadas.append(metodo)
                    return await original(*a, **k)
                return f

            setattr(h.lector, metodo, envolver())
        return llamadas

    async def test_sin_directos_cero_consultas_de_expansion(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a = await h.recuerdo("me gusta el jazz del sabado")
            b = await h.recuerdo("la tienda de discos de la esquina")
            await h.enlace(a, b)
            llamadas = await self._llamadas(h)
            traza = Traza()
            await traza.instalar(h.db)
            assert await h.recuperar("salsa") == ()
            await traza.retirar(h.db)
            assert llamadas == [] and traza.de_enlaces() == []
            assert h.descifrados.cargas == 0

    async def test_cupo_agotado_cero_consultas_de_expansion(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path, max_retrieved=2) as h:
            a = await h.recuerdo("el jazz del sabado", minutos=2)
            b = await h.recuerdo("el jazz del domingo", minutos=1)
            c = await h.recuerdo("la tienda de discos de la esquina")
            await h.enlace(a, c)
            llamadas = await self._llamadas(h)
            traza = Traza()
            await traza.instalar(h.db)
            assert ids(await h.recuperar("jazz")) == [a, b]
            await traza.retirar(h.db)
            assert llamadas == [] and traza.de_enlaces() == []

    async def test_presupuesto_de_contenido_agotado_cero_consultas(self, tmp_path: Path) -> None:
        """Solo la salida por presupuesto de CONTENIDO lo impide: el directo
        pequeño cabe en el bloque y el relacionado más barato también, pero el
        contenido de los directos ya suma `max_retrieval_chars`."""
        async with Arnes(tmp_path) as h:
            chico = await h.recuerdo("jazz corto", minutos=1)
            grande = await h.recuerdo(("jazz " + "x" * 1500)[:1490], minutos=2)
            r = await h.recuerdo("la tienda de discos")
            await h.enlace(chico, r)
            llamadas = await self._llamadas(h)
            h.descifrados.reiniciar()
            got = await h.recuperar("jazz")
            assert ids(got) == [grande, chico]
            assert llamadas == [] and h.descifrados.cargas == 0
            assert r not in h.descifrados.recuerdos

    async def test_un_directo_que_no_entraria_en_el_bloque_no_expande(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            corto = await h.recuerdo("jazz corto", minutos=2)
            largo = await h.recuerdo(("jazz " + "x" * 1500)[:1380], minutos=1)
            r = await h.recuerdo("la tienda de discos")
            await h.enlace(largo, r)
            traza = Traza()
            await traza.instalar(h.db)
            h.descifrados.reiniciar()
            got = await h.recuperar("jazz")
            await traza.retirar(h.db)
            assert ids(got) == [corto, largo]
            # El largo no entraría en el bloque: su relacionado sería huérfano.
            assert h.descifrados.cargas == 0 and r not in h.descifrados.recuerdos
            assert len([s for s in traza.de_enlaces() if "UNION" in s[0]]) == 1  # solo el corto

    async def test_bloque_sin_sitio_para_el_directo_cero_consultas(self, tmp_path: Path) -> None:
        contenido = "me gusta el jazz del sabado"
        async with Arnes(tmp_path, max_chars=len(contenido)) as h:
            a = await h.recuerdo(contenido)
            c = await h.recuerdo("x")
            await h.enlace(a, c)
            llamadas = await self._llamadas(h)
            assert ids(await h.recuperar("jazz")) == [a]
            assert llamadas == []
            assert h.descifrados.cargas == 0

    async def test_un_relacionado_no_desplaza_a_un_directo(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path, max_retrieved=3) as h:
            d1 = await h.recuerdo("el jazz del sabado", minutos=3)
            d2 = await h.recuerdo("el jazz del domingo", minutos=2)
            r = await h.recuerdo("la tienda de discos de la esquina")
            await h.enlace(d1, r, minutos=99)
            assert ids(await h.recuperar("jazz")) == [d1, d2, r]
            d3 = await h.recuerdo("el jazz del lunes", minutos=1)
            got = await h.recuperar("jazz")
            assert ids(got) == [d1, d2, d3]
            assert all(type(m) is RetrievedMemory for m in got)

    async def test_un_relacionado_que_no_cabe_se_salta_y_otro_menor_entra(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a = await h.recuerdo("me gusta el jazz del sabado")
            grande = await h.recuerdo("la tienda de discos de la esquina del centro")
            chico = await h.recuerdo("el vinilo")
            await h.enlace(a, grande, minutos=5)  # más reciente: se evalúa primero
            await h.enlace(a, chico, minutos=1)
            completo = await h.recuperar("jazz")
            assert ids(completo) == [a, grande, chico]
            # Presupuesto justo para el bloque con A y el pequeño: el grande no
            # cabe (coste REAL del bloque), se salta y el pequeño entra.
            justo = len(select_memory_block([completo[0], completo[2]], 10_000).text)
            ajustada = MemoryRetrievalService(
                MemoriesRepo(h.db), h.crypto, DIGEST, max_retrieved=6,
                max_retrieval_chars=justo, links=h.lector)
            got = await ajustada.retrieve(MemoryAccessContext(owner_id="max"), "jazz")
            assert ids(got) == [a, chico]
            assert select_memory_block(got, justo).included_ids == (a, chico)

    async def test_directos_que_llenan_el_bloque_no_expanden(self, tmp_path: Path) -> None:
        """Cinco directos de 150 caracteres: sobra presupuesto de CONTENIDO
        (750 de 1500) y cupo (5 de 6), pero el bloque real ya no admite ni el
        relacionado más barato: cero consultas de expansión, cero cargas."""
        async with Arnes(tmp_path) as h:
            directos = []
            for i in range(5):
                directos.append(await h.recuerdo(f"jazz {i:02d} " + "x" * 142, minutos=i))
            r = await h.recuerdo("la tienda de discos")
            await h.enlace(directos[-1], r)
            llamadas = await self._llamadas(h)
            got = await h.recuperar("jazz")
            assert ids(got) == list(reversed(directos))
            assert llamadas == [] and h.descifrados.cargas == 0

    async def test_el_cupo_se_alcanza_a_mitad_de_la_expansion(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path, max_retrieved=3) as h:
            a = await h.recuerdo("me gusta el jazz del sabado")
            vecinos = [await h.recuerdo(f"vecino numero {i}") for i in range(5)]
            for i, v in enumerate(vecinos):
                await h.enlace(a, v, minutos=i)
            h.descifrados.reiniciar()
            got = await h.recuperar("jazz")
            assert ids(got) == [a, vecinos[4], vecinos[3]]
            # Ningún contenido más allá del cupo se descifra.
            assert h.descifrados.recuerdos == [a, vecinos[4], vecinos[3]]

    async def test_el_tope_cuenta_enlaces_antes_de_filtrar(self, tmp_path: Path) -> None:
        """Los 8 enlaces más recientes van a otros directos o a extremos
        desactualizados: el 9.º, válido pero más antiguo, no se alcanza."""
        async with Arnes(tmp_path, max_retrieved=20, max_chars=10_000) as h:
            a = await h.recuerdo("me gusta el jazz del sabado", minutos=10)
            otros_directos = [await h.recuerdo(f"el jazz numero {i}", minutos=i) for i in range(4)]
            desactualizados = [await h.recuerdo(f"vecino viejo {i}") for i in range(4)]
            valido = await h.recuerdo("la tienda de discos")
            await h.enlace(a, valido, minutos=1)
            for i, d in enumerate(otros_directos):
                await h.enlace(a, d, minutos=20 + i)
            for i, v in enumerate(desactualizados):
                await h.enlace(a, v, minutos=30 + i, b_version=0)  # sellado con otra versión
            got = await h.recuperar("jazz")
            assert valido not in ids(got)
            assert all(type(m) is RetrievedMemory for m in got)


class TestConservacionConLector:
    """Con el lector compuesto y SIN enlaces, la recuperación es la de M1."""

    @pytest.mark.parametrize("n, expande", [(3, True), (9, False)])
    async def test_con_lector_y_sin_enlaces_es_m1(self, tmp_path: Path, n: int, expande: bool) -> None:
        # Con 3 directos queda cupo: la expansión SÍ corre (y no encuentra
        # nada). Con 9 el cupo se llena y ni siquiera corre.
        async with Arnes(tmp_path) as h:
            for i in range(n):
                await h.recuerdo(f"el jazz numero {i}", minutos=i)
            traza = Traza()
            await traza.instalar(h.db)
            con = await h.recuperar("jazz")
            await traza.retirar(h.db)
            sin = await MemoryRetrievalService(
                MemoriesRepo(h.db), h.crypto, DIGEST, max_retrieved=6,
                max_retrieval_chars=1500).retrieve(
                    MemoryAccessContext(owner_id="max"), "jazz")
            assert con == sin
            assert all(type(m) is RetrievedMemory for m in con)
            assert select_memory_block(con, 1500) == select_memory_block(sin, 1500)
            assert bool(traza.de_enlaces()) is expande


# ---------------------------------------------------------------------------
# 3 · La relación no concede permisos
# ---------------------------------------------------------------------------


class TestPuertas:
    @pytest.mark.parametrize("sensibilidad", ["private", "highly_sensitive"])
    async def test_relacionado_alterado_a_sensible_no_se_descifra(
        self, tmp_path: Path, sensibilidad: str
    ) -> None:
        # Alteración simulada del almacenamiento: la columna cambia y la versión no.
        async with Arnes(tmp_path) as h:
            a = await h.recuerdo("me gusta el jazz del sabado")
            b = await h.recuerdo("la tienda de discos de la esquina")
            await h.enlace(a, b)
            await h.db.execute("UPDATE memories SET sensitivity = ? WHERE id = ?", (sensibilidad, b))
            h.descifrados.reiniciar()
            assert ids(await h.recuperar("jazz")) == [a]
            assert b not in h.descifrados.recuerdos

    async def test_columna_rebajada_a_cotidiana_la_detiene_el_sobre(self, tmp_path: Path) -> None:
        """La dirección peligrosa de la alteración: la columna dice `everyday`
        pero el sobre sellado dice `private`, con la misma versión. Pasa la
        puerta en SQL y la versión; lo detiene el ligado del sobre, DESPUÉS de
        un único descifrado. No entra y nada se repara."""
        async with Arnes(tmp_path) as h:
            a = await h.recuerdo("me gusta el jazz del sabado")
            p = await h.recuerdo("mi diagnostico reservado", sensitivity=Sensitivity.PRIVATE)
            await h.enlace(a, p)
            await h.db.execute("UPDATE memories SET sensitivity = 'everyday' WHERE id = ?", (p,))
            h.descifrados.reiniciar()
            got = await h.recuperar("jazz")
            assert ids(got) == [a]
            assert h.descifrados.recuerdos.count(p) == 1
            assert "diagnostico" not in (select_memory_block(got, 1500).text or "")

    async def test_ampliar_la_politica_de_enlaces_no_amplia_lo_recuperado(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """Aunque un día P2 permitiera relacionar privados, un salto no trae
        privados: la puerta de los relacionados es propia y fija en lo ambiental."""
        from asuna.core.memory import links as modulo_enlaces

        monkeypatch.setattr(modulo_enlaces, "LINKABLE_SENSITIVITIES",
                            (Sensitivity.EVERYDAY, Sensitivity.PERSONAL, Sensitivity.PRIVATE))
        async with Arnes(tmp_path) as h:
            a = await h.recuerdo("me gusta el jazz del sabado")
            p = await h.recuerdo("mi diagnostico reservado", sensitivity=Sensitivity.PRIVATE)
            await h.enlace(a, p)
            for intent in (AccessIntent.DIRECT_QUERY, AccessIntent.DIRECT_QUERY_CONFIRMED):
                h.descifrados.reiniciar()
                assert ids(await h.recuperar("jazz", intent=intent)) == [a]
                assert p not in h.descifrados.recuerdos
        # Y en un intérprete nuevo, ampliando la política ANTES de importar la
        # recuperación: la puerta de los relacionados no la hereda.
        import subprocess
        import sys

        codigo = (
            "from asuna.core.memory import links\n"
            "from asuna.core.memory.models import Sensitivity\n"
            "links.LINKABLE_SENSITIVITIES = (Sensitivity.EVERYDAY, Sensitivity.PERSONAL, Sensitivity.PRIVATE)\n"
            "from asuna.core.memory import retrieval\n"
            "print(Sensitivity.PRIVATE in retrieval.RELATED_SENSITIVITIES)\n"
        )
        salida = subprocess.run([sys.executable, "-c", codigo], capture_output=True, text=True, check=True)
        assert salida.stdout.strip() == "False"

    async def test_un_enlace_a_un_privado_no_se_sigue_ni_con_intencion_directa(self, tmp_path: Path) -> None:
        # P2: la primera versión solo relaciona everyday/personal. Un enlace que
        # llegue a un privado (fuera del producto) no amplía la puerta.
        async with Arnes(tmp_path) as h:
            a = await h.recuerdo("me gusta el jazz del sabado")
            p = await h.recuerdo("mi diagnostico reservado", sensitivity=Sensitivity.PRIVATE,
                                 category=CategoryGeneral.SALUD)
            await h.enlace(a, p)
            for intent in AccessIntent:
                h.descifrados.reiniciar()
                assert ids(await h.recuperar("jazz", intent=intent)) == [a]
                assert p not in h.descifrados.recuerdos

    async def test_un_directo_privado_no_expande(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a = await h.recuerdo("mi jazz secreto", sensitivity=Sensitivity.PRIVATE)
            b = await h.recuerdo("la tienda de discos de la esquina")
            await h.enlace(a, b)
            traza = Traza()
            await traza.instalar(h.db)
            got = await h.recuperar("jazz", intent=AccessIntent.DIRECT_QUERY)
            await traza.retirar(h.db)
            assert ids(got) == [a]
            assert traza.de_enlaces() == []

    async def test_la_categoria_pedida_filtra_a_los_relacionados(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a = await h.recuerdo("me gusta el jazz del sabado")
            persona = await h.recuerdo("mi primo Ramiro toca el bajo", sensitivity=Sensitivity.PERSONAL,
                                       category=CategoryGeneral.PERSONAS, clase=MemoryClass.PERSON)
            cotidiano = await h.recuerdo("la tienda de discos de la esquina")
            await h.enlace(a, persona, minutos=2)
            await h.enlace(a, cotidiano, minutos=1)
            assert ids(await h.recuperar("jazz")) == [a, persona, cotidiano]
            h.descifrados.reiniciar()
            got = await h.recuperar("jazz", category=CategoryGeneral.COTIDIANO)
            assert ids(got) == [a, cotidiano]
            assert persona not in h.descifrados.recuerdos

    async def test_carga_de_otro_propietario_no_se_sigue(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a = await h.recuerdo("me gusta el jazz del sabado")
            b = await h.recuerdo("la tienda de discos de la esquina")
            lid = await h.enlace(a, b, payload_owner="ana")
            antes = await h.carga(lid)
            assert ids(await h.recuperar("jazz")) == [a]
            assert await h.carga(lid) == antes  # sin reparar

    async def test_extremo_de_otro_propietario_no_se_revela(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a = await h.recuerdo("me gusta el jazz del sabado")
            ajeno = await h.recuerdo("el disco favorito de Ana", owner="ana")
            await h.enlace(a, ajeno, b_version=1)
            h.descifrados.reiniciar()
            assert ids(await h.recuperar("jazz")) == [a]
            assert ajeno not in h.descifrados.recuerdos


# ---------------------------------------------------------------------------
# 4 · Integridad: se omite, no se repara
# ---------------------------------------------------------------------------


class TestIntegridad:
    async def test_carga_que_no_abre(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a = await h.recuerdo("me gusta el jazz del sabado")
            b = await h.recuerdo("la tienda de discos de la esquina")
            c = await h.recuerdo("el vinilo rayado")
            roto = await h.enlace(a, b, minutos=2)
            await h.enlace(a, c, minutos=1)
            await h.db.execute("UPDATE memory_links SET payload_ciphertext = x'00ff' WHERE id = ?", (roto,))
            assert ids(await h.recuperar("jazz")) == [a, c]
            assert await h.carga(roto) == (b"\x00\xff", 1)

    async def test_carga_de_texto_no_revienta(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a = await h.recuerdo("me gusta el jazz del sabado")
            b = await h.recuerdo("la tienda de discos de la esquina")
            roto = await h.enlace(a, b)
            await h.db.execute("UPDATE memory_links SET payload_ciphertext = 'texto' WHERE id = ?", (roto,))
            assert ids(await h.recuperar("jazz")) == [a]

    async def test_carga_de_otro_enlace(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a = await h.recuerdo("me gusta el jazz del sabado")
            b = await h.recuerdo("la tienda de discos de la esquina")
            c = await h.recuerdo("el vinilo rayado")
            d = await h.recuerdo("la radio del coche")
            l1 = await h.enlace(a, b)
            l2 = await h.enlace(c, d)
            ajena, _ = await h.carga(l2)
            await h.db.execute("UPDATE memory_links SET payload_ciphertext = ? WHERE id = ?", (ajena, l1))
            assert ids(await h.recuperar("jazz")) == [a]

    async def test_carga_autoenlazada(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a = await h.recuerdo("me gusta el jazz del sabado")
            b = await h.recuerdo("la tienda de discos de la esquina")
            lid = await h.enlace(a, b)
            falsa = MemoryLinkEnvelope(link_id=lid, owner_id="max", a_id=a, b_id=a, a_version=1,
                                       b_version=1, provenance_at=BASE.date().isoformat())
            await h.db.execute(
                "UPDATE memory_links SET payload_ciphertext = ? WHERE id = ?",
                (h.crypto.encrypt(falsa.model_dump_json().encode("utf-8")), lid))
            assert ids(await h.recuperar("jazz")) == [a]

    async def test_fechas_malformadas_no_tumban_la_expansion(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a = await h.recuerdo("me gusta el jazz del sabado")
            b = await h.recuerdo("la tienda de discos de la esquina")
            c = await h.recuerdo("el vinilo rayado")
            d = await h.recuerdo("la radio del coche")
            lb = await h.enlace(a, b, minutos=3)
            await h.enlace(a, c, minutos=2)
            await h.enlace(a, d, minutos=1)
            # Enlace con marca de tiempo corrupta (se sigue: el descubrimiento no
            # interpreta fechas) y extremo con fecha de alta corrupta (se omite).
            await h.db.execute("UPDATE memory_links SET created_at = 'no-es-fecha' WHERE id = ?", (lb,))
            await h.db.execute("UPDATE memories SET created_at = 'no-es-fecha' WHERE id = ?", (c,))
            assert ids(await h.recuperar("jazz")) == [a, b, d]

    async def test_par_indexado_alterado_con_el_directo_como_extremo_real(self, tmp_path: Path, caplog) -> None:
        """Solo la comprobación del par lo detiene: la carga (auténtica) es
        A↔C, así que A sí es un extremo real; el índice se reescribió a A↔B."""
        async with Arnes(tmp_path) as h:
            a = await h.recuerdo("me gusta el jazz del sabado")
            b = await h.recuerdo("la tienda de discos de la esquina")
            c = await h.recuerdo("el vinilo rayado")
            lid = await h.enlace(a, c)
            low, high = canonical_pair(link_endpoint_digest(DIGEST, "max", a),
                                       link_endpoint_digest(DIGEST, "max", b))
            await h.db.execute("UPDATE memory_links SET endpoint_low = ?, endpoint_high = ? WHERE id = ?",
                               (low, high, lid))
            h.descifrados.reiniciar()
            caplog.set_level("WARNING")
            assert ids(await h.recuperar("jazz")) == [a]
            assert c not in h.descifrados.recuerdos and b not in h.descifrados.recuerdos
            fila = await h.db.fetch_one("SELECT endpoint_low, endpoint_high FROM memory_links WHERE id = ?", (lid,))
            assert (fila["endpoint_low"], fila["endpoint_high"]) == (low, high)  # sin reparar
            assert lid in caplog.text

    async def test_una_reconfirmacion_activada_por_alteracion_no_se_sigue(self, tmp_path: Path) -> None:
        """Solo `reconfirms` lo detiene: se borra el enlace viejo y la propuesta
        de reconfirmación (sellada con las versiones VIGENTES, id propio y el
        mismo par) se pasa a activa en claro, sin tocar su carga."""
        async with Arnes(tmp_path) as h:
            a = await h.recuerdo("me gusta el jazz del sabado")
            b = await h.recuerdo("la tienda de discos de la esquina")
            lid = await h.enlazar_por_servicio(a, b)
            await h.corregir(b, "la tienda de discos del centro")
            out = await h.enlaces.propose_reconfirmation("sr", lid)
            await h.db.execute("DELETE FROM memory_links WHERE id = ?", (lid,))
            await h.db.execute(
                "UPDATE memory_links SET status = 'active', expires_at = NULL, session_id = NULL"
                " WHERE id = ?", (out.link_id,))
            antes = await h.carga(out.link_id)
            h.descifrados.reiniciar()
            assert ids(await h.recuperar("jazz")) == [a]
            assert b not in h.descifrados.recuerdos
            assert await h.carga(out.link_id) == antes

    async def test_marcas_de_tiempo_binarias_no_tumban_la_expansion(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a = await h.recuerdo("me gusta el jazz del sabado")
            b = await h.recuerdo("la tienda de discos de la esquina")
            c = await h.recuerdo("el vinilo rayado")
            d = await h.recuerdo("la radio del coche")
            await h.enlace(a, b, minutos=3)
            await h.enlace(a, c, minutos=2)
            await h.enlace(a, d, minutos=1)
            await h.db.execute("UPDATE memories SET created_at = x'00' WHERE id = ?", (b,))
            await h.db.execute("UPDATE memories SET updated_at = x'01' WHERE id = ?", (c,))
            assert ids(await h.recuperar("jazz")) == [a, d]

    async def test_par_indexado_alterado_no_se_sigue(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a = await h.recuerdo("me gusta el jazz del sabado")
            b = await h.recuerdo("la tienda de discos de la esquina")
            c = await h.recuerdo("el vinilo rayado")
            lid = await h.enlace(b, c)
            low, high = canonical_pair(link_endpoint_digest(DIGEST, "max", a),
                                       link_endpoint_digest(DIGEST, "max", c))
            await h.db.execute("UPDATE memory_links SET endpoint_low = ?, endpoint_high = ? WHERE id = ?",
                               (low, high, lid))
            h.descifrados.reiniciar()
            assert ids(await h.recuperar("jazz")) == [a]
            assert b not in h.descifrados.recuerdos and c not in h.descifrados.recuerdos
            fila = await h.db.fetch_one("SELECT endpoint_low, endpoint_high FROM memory_links WHERE id = ?", (lid,))
            assert (fila["endpoint_low"], fila["endpoint_high"]) == (low, high)  # sin reparar

    async def test_una_propuesta_pendiente_no_se_sigue(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a = await h.recuerdo("me gusta el jazz del sabado")
            b = await h.recuerdo("la tienda de discos de la esquina")
            await h.enlaces.propose("sp", a, b)
            assert ids(await h.recuperar("jazz")) == [a]

    async def test_una_reconfirmacion_pendiente_no_se_sigue(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a = await h.recuerdo("me gusta el jazz del sabado")
            b = await h.recuerdo("la tienda de discos de la esquina")
            lid = await h.enlazar_por_servicio(a, b)
            await h.corregir(b, "la tienda de discos del centro")
            await h.enlaces.propose_reconfirmation("sr", lid)
            assert ids(await h.recuperar("jazz")) == [a]


# ---------------------------------------------------------------------------
# 5 · Versiones: una corrección no reconfirma
# ---------------------------------------------------------------------------


class TestVersiones:
    async def test_un_extremo_corregido_deja_de_seguirse(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a = await h.recuerdo("me gusta el jazz del sabado")
            b = await h.recuerdo("la tienda de discos de la esquina")
            await h.enlazar_por_servicio(a, b)
            assert ids(await h.recuperar("jazz")) == [a, b]
            await h.corregir(b, "la tienda de discos del centro")
            assert ids(await h.recuperar("jazz")) == [a]

    async def test_un_directo_corregido_no_expande(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a = await h.recuerdo("me gusta el jazz del sabado")
            b = await h.recuerdo("la tienda de discos de la esquina")
            await h.enlazar_por_servicio(a, b)
            await h.corregir(a, "me gusta el jazz del domingo")
            got = await h.recuperar("jazz")
            assert ids(got) == [a] and got[0].content == "me gusta el jazz del domingo"

    async def test_reconfirmar_vuelve_a_traerlo(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a = await h.recuerdo("me gusta el jazz del sabado")
            b = await h.recuerdo("la tienda de discos de la esquina")
            lid = await h.enlazar_por_servicio(a, b)
            await h.corregir(b, "la tienda de discos del centro")
            await h.enlaces.propose_reconfirmation("sr", lid)
            assert (await h.enlaces.confirm("sr")).kind == "reconfirmed"
            got = await h.recuperar("jazz")
            assert ids(got) == [a, b] and got[1].content == "la tienda de discos del centro"


# ---------------------------------------------------------------------------
# 6 · Intercalaciones de olvido y corrección, en puntos definidos
# ---------------------------------------------------------------------------


class TestIntercalaciones:
    async def _par(self, h: Arnes) -> tuple[str, str, str]:
        a = await h.recuerdo("me gusta el jazz del sabado")
        b = await h.recuerdo("la tienda de discos de la esquina")
        lid = await h.enlazar_por_servicio(a, b)
        return a, b, lid

    # -- tras la lectura de M1, antes de la expansión --

    async def test_olvidar_el_relacionado_tras_m1(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b, _ = await self._par(h)
            tras(h.recuperacion._memories, "find_active_by_terms", lambda: h.memorias.forget_by_id(b))
            h.descifrados.reiniciar()
            assert ids(await h.recuperar("jazz")) == [a]
            assert b not in h.descifrados.recuerdos

    async def test_corregir_el_relacionado_tras_m1(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b, _ = await self._par(h)
            tras(h.recuperacion._memories, "find_active_by_terms",
                 lambda: h.corregir(b, "la tienda de discos del centro"))
            assert ids(await h.recuperar("jazz")) == [a]

    async def test_olvidar_el_directo_tras_m1_lo_retira(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b, _ = await self._par(h)
            tras(h.recuperacion._memories, "find_active_by_terms", lambda: h.memorias.forget_by_id(a))
            # CAMBIO DE EXPECTATIVA (correctivo de M2-C, decisión del usuario): hasta
            # 7425dd5 se exigía conservar el directo como lo leyó M1 (paridad).
            # Ahora la instantánea, que corre siempre tras el descubrimiento,
            # detecta la invalidación y el directo se RETIRA, sin sustituirlo por
            # su versión nueva en este turno.
            assert ids(await h.recuperar("jazz")) == []

    async def test_corregir_el_directo_tras_m1_lo_retira_sin_sustituirlo(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b, lid = await self._par(h)
            # Una reconfirmación que ya siguiera la versión nueva tampoco vale:
            # el contenido del directo en este turno es el que leyó M1.
            async def corregir_y_reconfirmar() -> None:
                await h.corregir(a, "me gusta el jazz del domingo")
                await h.enlaces.propose_reconfirmation("sr", lid)
                assert (await h.enlaces.confirm("sr")).kind == "reconfirmed"

            original = h.recuperacion._memories.find_active_by_terms
            tras(h.recuperacion._memories, "find_active_by_terms", corregir_y_reconfirmar)
            # CAMBIO DE EXPECTATIVA (correctivo de M2-C, decisión del usuario): hasta
            # 7425dd5 se exigía conservar el directo como lo leyó M1 (paridad).
            # Ahora la instantánea, que corre siempre tras el descubrimiento,
            # detecta la invalidación y el directo se RETIRA, sin sustituirlo por
            # su versión nueva en este turno.
            assert ids(await h.recuperar("jazz")) == []
            # El turno siguiente, ya sin carrera, selecciona la versión nueva y
            # sigue el enlace reconfirmado.
            h.recuperacion._memories.find_active_by_terms = original
            got = await h.recuperar("jazz")
            assert ids(got) == [a, b] and got[0].content == "me gusta el jazz del domingo"

    async def test_corregir_el_directo_tras_m1_sin_reconfirmar_lo_retira(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b, _ = await self._par(h)
            # El enlace sigue sellado con la versión que leyó M1, pero el
            # directo ya no está en esa versión.
            tras(h.recuperacion._memories, "find_active_by_terms",
                 lambda: h.corregir(a, "me gusta el jazz del domingo"))
            # CAMBIO DE EXPECTATIVA (correctivo de M2-C, decisión del usuario): hasta
            # 7425dd5 se exigía conservar el directo como lo leyó M1 (paridad).
            # Ahora la instantánea, que corre siempre tras el descubrimiento,
            # detecta la invalidación y el directo se RETIRA, sin sustituirlo por
            # su versión nueva en este turno.
            assert ids(await h.recuperar("jazz")) == []

    async def test_el_primero_valido_decide_la_procedencia(self, tmp_path: Path) -> None:
        """O está enlazado a D1 (enlace desactualizado: O se corrigió después)
        y a D2 (enlace nuevo, vigente). Entra UNA vez, vía D2."""
        async with Arnes(tmp_path) as h:
            d1 = await h.recuerdo("el jazz del sabado", minutos=3)
            d2 = await h.recuerdo("el jazz del domingo", minutos=2)
            o = await h.recuerdo("la tienda de discos de la esquina")
            await h.enlazar_por_servicio(d1, o, "s1o")
            await h.corregir(o, "la tienda de discos del centro")
            await h.enlazar_por_servicio(d2, o, "s2o")
            got = await h.recuperar("jazz")
            assert ids(got) == [d1, d2, o] and via(got[2]) == d2

    async def test_un_directo_que_cambio_nunca_entra_como_relacionado(self, tmp_path: Path) -> None:
        """D1 se corrige entre la lectura de M1 y la expansión y además se
        reconfirma su enlace con D2: D1 se retira del turno y NO vuelve a entrar
        como relacionado con su contenido nuevo; D2 sigue."""
        async with Arnes(tmp_path) as h:
            d1 = await h.recuerdo("el jazz del sabado", minutos=3)
            d2 = await h.recuerdo("el jazz del domingo", minutos=2)
            lid = await h.enlazar_por_servicio(d2, d1, "s21")

            async def corregir_y_reconfirmar() -> None:
                await h.corregir(d1, "el jazz del sabado por la noche")
                await h.enlaces.propose_reconfirmation("sr", lid)
                assert (await h.enlaces.confirm("sr")).kind == "reconfirmed"

            tras(h.recuperacion._memories, "find_active_by_terms", corregir_y_reconfirmar)
            got = await h.recuperar("jazz")
            # CAMBIO DE EXPECTATIVA (correctivo de M2-C, decisión del usuario): hasta
            # 7425dd5 se exigía conservar el directo como lo leyó M1 (paridad).
            # Ahora la instantánea, que corre siempre tras el descubrimiento,
            # detecta la invalidación y el directo se RETIRA, sin sustituirlo por
            # su versión nueva en este turno.
            assert ids(got) == [d2]
            assert all(type(m) is RetrievedMemory for m in got)

    # -- entre el descubrimiento (A) y el punto de consistencia (B) --

    async def test_olvidar_el_relacionado_entre_a_y_b(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b, _ = await self._par(h)
            tras(h.lector, "discover", lambda: h.memorias.forget_by_id(b))
            h.descifrados.reiniciar()
            assert ids(await h.recuperar("jazz")) == [a]
            assert b not in h.descifrados.recuerdos

    async def test_corregir_el_relacionado_entre_a_y_b(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b, _ = await self._par(h)
            tras(h.lector, "discover", lambda: h.corregir(b, "la tienda de discos del centro"))
            assert ids(await h.recuperar("jazz")) == [a]

    async def test_desvincular_entre_a_y_b(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b, lid = await self._par(h)
            tras(h.lector, "discover", lambda: h.enlaces.unlink(lid))
            assert ids(await h.recuperar("jazz")) == [a]

    async def test_resellar_entre_a_y_b_omite_el_enlace_en_este_turno(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b, lid = await self._par(h)
            # El enlace es VIGENTE: solo el cambio de bytes explica la omisión.
            assert ids(await h.recuperar("jazz")) == [a, b]
            await h.enlaces.propose_reconfirmation("sr", lid)

            async def confirmar() -> None:
                assert (await h.enlaces.confirm("sr")).kind == "reconfirmed"

            original = h.lector.discover
            tras(h.lector, "discover", confirmar)
            # La carga que se autenticó ya no es la de la fila: no se sigue.
            assert ids(await h.recuperar("jazz")) == [a]
            h.lector.discover = original
            assert ids(await h.recuperar("jazz")) == [a, b]  # el turno siguiente

    # -- después del punto de consistencia --

    async def test_olvidar_tras_el_punto_de_consistencia_no_retira_este_turno(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b, _ = await self._par(h)
            original = h.lector.snapshot
            tras(h.lector, "snapshot", lambda: h.memorias.forget_by_id(b))
            # Lo leído en la instantánea se usa en este turno (no se promete más).
            assert ids(await h.recuperar("jazz")) == [a, b]
            h.lector.snapshot = original
            # Sin cachés: el turno siguiente ya no lo ve.
            assert ids(await h.recuperar("jazz")) == [a]

    async def test_la_instantanea_no_mezcla_estados(self, tmp_path: Path, monkeypatch) -> None:
        """Dentro de la lectura B, OTRA conexión (como la CLI en otro proceso)
        desvincula y corrige el relacionado entre dos sentencias. La
        instantánea no ve ninguna de las dos cosas: el resultado corresponde a
        un solo instante."""
        async with Arnes(tmp_path) as h:
            a, b, lid = await self._par(h)
            original = memory_link_expansion.active_memory_row_on_conn
            escrito: list[bool] = []

            def leer_extremo(conn, owner_id, memory_id, **kwargs):  # noqa: ANN001, ANN003, ANN202
                if memory_id == b and not escrito:
                    otra = sqlite3.connect(str(h.path), timeout=5)
                    try:
                        otra.execute("BEGIN IMMEDIATE")
                        otra.execute("DELETE FROM memory_links WHERE id = ?", (lid,))
                        otra.execute("UPDATE memories SET row_version = row_version + 1 WHERE id = ?", (b,))
                        otra.execute("COMMIT")
                    finally:
                        otra.close()
                    escrito.append(True)
                return original(conn, owner_id, memory_id, **kwargs)

            monkeypatch.setattr(memory_link_expansion, "active_memory_row_on_conn", leer_extremo)
            got = await h.recuperar("jazz")
            assert escrito == [True]
            assert ids(got) == [a, b] and got[1].content == "la tienda de discos de la esquina"
            monkeypatch.setattr(memory_link_expansion, "active_memory_row_on_conn", original)
            assert ids(await h.recuperar("jazz")) == [a]

    async def test_control_una_escritura_antes_de_la_primera_lectura_si_se_ve(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """La instantánea la fija la PRIMERA lectura dentro del BEGIN, no el
        BEGIN: una escritura ajena confirmada antes de esa lectura se ve."""
        async with Arnes(tmp_path) as h:
            a, b, lid = await self._par(h)
            original = memory_link_expansion.active_memory_row_on_conn
            escrito: list[bool] = []

            def leer(conn, owner_id, memory_id, **kwargs):  # noqa: ANN001, ANN003, ANN202
                if memory_id == a and not escrito:  # la primera sentencia de la lectura B
                    otra = sqlite3.connect(str(h.path), timeout=5)
                    try:
                        otra.execute("BEGIN IMMEDIATE")
                        otra.execute("DELETE FROM memory_links WHERE id = ?", (lid,))
                        otra.execute("COMMIT")
                    finally:
                        otra.close()
                    escrito.append(True)
                return original(conn, owner_id, memory_id, **kwargs)

            monkeypatch.setattr(memory_link_expansion, "active_memory_row_on_conn", leer)
            assert ids(await h.recuperar("jazz")) == [a]
            assert escrito == [True]

    async def test_sin_la_transaccion_la_lectura_mezclaria_estados(self, tmp_path: Path, monkeypatch) -> None:
        """Comprobación por mutación: con la transacción anulada, la MISMA
        escritura ajena a mitad de la lectura B sí se ve (el enlace se leyó
        antes y el extremo después). Es la transacción la que da el punto único."""
        import contextlib

        async with Arnes(tmp_path) as h:
            a, b, lid = await self._par(h)
            original = memory_link_expansion.active_memory_row_on_conn
            escrito: list[bool] = []

            def leer(conn, owner_id, memory_id, **kwargs):  # noqa: ANN001, ANN003, ANN202
                if memory_id == b and not escrito:
                    otra = sqlite3.connect(str(h.path), timeout=5)
                    try:
                        otra.execute("BEGIN IMMEDIATE")
                        otra.execute("DELETE FROM memory_links WHERE id = ?", (lid,))
                        otra.execute("UPDATE memories SET row_version = row_version + 1 WHERE id = ?", (b,))
                        otra.execute("COMMIT")
                    finally:
                        otra.close()
                    escrito.append(True)
                return original(conn, owner_id, memory_id, **kwargs)

            monkeypatch.setattr(memory_link_expansion, "active_memory_row_on_conn", leer)
            monkeypatch.setattr(memory_link_expansion, "transaction",
                                lambda conn, immediate=False: contextlib.nullcontext())
            assert ids(await h.recuperar("jazz")) == [a]  # vio la versión nueva: estados mezclados
            assert escrito == [True]


# ---------------------------------------------------------------------------
# 7 · Planes de las lecturas nuevas: sin recorrer
# ---------------------------------------------------------------------------


class TestPlanesYPuertasEnSQL:
    async def _escena(self, h: Arnes) -> tuple[str, str, str, str]:
        for i in range(30):
            await h.recuerdo(f"relleno numero {i}")
        a = await h.recuerdo("me gusta el jazz del sabado")
        privado = await h.recuerdo("mi diagnostico reservado", sensitivity=Sensitivity.PRIVATE)
        persona = await h.recuerdo("mi primo toca el bajo", sensitivity=Sensitivity.PERSONAL,
                                   category=CategoryGeneral.PERSONAS, clase=MemoryClass.PERSON)
        cotidiano = await h.recuerdo("la tienda de discos")
        for n, otro in enumerate((privado, persona, cotidiano)):
            await h.enlace(a, otro, minutos=n)
        return a, privado, persona, cotidiano

    async def test_las_sentencias_ejecutadas_no_recorren(self, tmp_path: Path) -> None:
        """Se capturan en la conexión las sentencias que de verdad ejecutan el
        descubrimiento y la instantánea (con y sin categoría) y se explica su
        plan tal cual: ninguna recorre; las puntuales van por id y el
        descubrimiento por los índices de extremo."""
        async with Arnes(tmp_path) as h:
            await self._escena(h)
            traza = Traza()
            await traza.instalar(h.db)
            await h.recuperar("jazz")
            await h.recuperar("jazz", category=CategoryGeneral.COTIDIANO)
            await traza.retirar(h.db)
            ejecutadas = [sql for sql, _ in traza.sentencias
                          if ("memory_links" in sql or "FROM memories WHERE owner_id" in sql)
                          and "memory_terms" not in sql]
            assert any("UNION" in sql for sql in ejecutadas)
            assert any("category_general = " in sql for sql in ejecutadas)

            def planes(conn: sqlite3.Connection) -> list[tuple[str, str]]:
                return [(sql, " | ".join(r["detail"] for r in conn.execute("EXPLAIN QUERY PLAN " + sql)))
                        for sql in ejecutadas]

            for sql, plan in await h.db.run(planes):
                assert "SCAN" not in plan, plan
                assert "status=?" not in plan, plan
                if "UNION" in sql:
                    assert "endpoint_low=?" in plan and "endpoint_high=?" in plan, plan
                else:
                    assert "id=?" in plan, plan

    async def test_las_puertas_del_relacionado_van_en_sql(self, tmp_path: Path) -> None:
        """La instantánea ni siquiera DEVUELVE la fila de un extremo fuera de la
        puerta o de la categoría: la puerta está en SQL, no solo en Python."""
        async with Arnes(tmp_path) as h:
            a, privado, persona, cotidiano = await self._escena(h)
            vistas: list = []
            original = h.lector.snapshot

            async def espiar(*args: object, **kwargs: object):  # noqa: ANN202
                resultado = await original(*args, **kwargs)
                vistas.append(resultado)
                return resultado

            h.lector.snapshot = espiar
            traza = Traza()
            await traza.instalar(h.db)
            assert ids(await h.recuperar("jazz")) == [a, cotidiano, persona]
            assert set(vistas[-1].related) == {persona, cotidiano}
            assert ids(await h.recuperar("jazz", category=CategoryGeneral.COTIDIANO)) == [a, cotidiano]
            assert set(vistas[-1].related) == {cotidiano}
            await traza.retirar(h.db)
            lecturas = [sql for sql, _ in traza.sentencias
                        if "FROM memories WHERE owner_id" in sql and "memory_terms" not in sql
                        and "sensitivity IN" in sql]
            assert lecturas and all("'everyday', 'personal'" in sql for sql in lecturas)
            assert any("category_general = 'cotidiano'" in sql for sql in lecturas)


# ---------------------------------------------------------------------------
# 9 · Petición real de ConversationService
# ---------------------------------------------------------------------------


def _referencia(provider: FakeProvider) -> str:
    request = provider.captured_requests[-1]
    assert "[recuerdos]" not in request.system and "via=" not in request.system
    referencias = [m.content for m in request.messages if m.content.startswith(REFERENCE_DATA_OPEN)]
    assert len(referencias) == 1
    return referencias[0]


def conversacion(h: Arnes, tmp_path: Path, nombre: str = "persona") -> tuple[ConversationService, FakeProvider]:
    persona = tmp_path / nombre
    persona.mkdir()
    for n, c in PERSONA_FILES.items():
        (persona / n).write_text(c, encoding="utf-8")
    provider = FakeProvider(capture_requests=True)
    conv = ConversationService(
        persona_loader=PersonaLoader(persona),
        session=SessionService(SessionStateRepo(h.db)),
        working_memory=WorkingMemoryService(MemoryRecordsRepo(h.db), ttl_hours=36),
        gateway=LLMGateway(provider), scope_guard=ScopeGuard(),
        memories=MemoryCapability(h.memorias, "max"), memory_retrieval=h.recuperacion,
        cutoff_repo=ContextCutoffRepo(h.db), owner_id="max")
    return conv, provider


class TestPeticionReal:
    async def test_el_relacionado_permitido_llega_como_referencia_y_los_excluidos_no(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a = await h.recuerdo("me gusta el jazz del sabado")
            b = await h.recuerdo("la tienda de discos de la esquina")
            c = await h.recuerdo("el dueno se llama Ramiro")           # segundo salto
            d = await h.recuerdo("la radio del coche vieja")           # enlace desactualizado
            e = await h.recuerdo("los audifonos rotos del estudio")    # carga discordante
            await h.enlazar_por_servicio(a, b, "s-ab")
            await h.enlazar_por_servicio(b, c, "s-bc")
            await h.enlazar_por_servicio(a, d, "s-ad")
            le = await h.enlazar_por_servicio(a, e, "s-ae")
            await h.corregir(d, "la radio del coche nueva")
            await h.db.execute("UPDATE memory_links SET payload_ciphertext = x'00' WHERE id = ?", (le,))
            conv, provider = conversacion(h, tmp_path)
            await conv.handle("s1", "¿pongo jazz hoy?", now=BASE + timedelta(hours=1))
            ref = _referencia(provider)
            assert f"[recuerdo] id={a} clase=preference fecha=2026-07-22 origen=peticion_explicita_de_max\n" in ref
            assert (f"[recuerdo] id={b} via=relacionado_con:{a} clase=preference fecha=2026-07-22 "
                    "origen=peticion_explicita_de_max\nla tienda de discos de la esquina\n") in ref
            for fuera in ("Ramiro", "la radio del coche", "audifonos"):
                assert fuera not in ref
            assert ref.count("via=") == 1

    async def test_sin_enlaces_la_peticion_es_la_de_m1(self, tmp_path: Path) -> None:
        peticiones = []
        for con_lector in (True, False):
            sub = tmp_path / ("con" if con_lector else "sin")
            sub.mkdir()
            async with Arnes(sub, con_lector=con_lector) as h:
                await h.recuerdo("me gusta el jazz del sabado", memory_id="1" * 32)
                await h.recuerdo("el jazz del domingo", memory_id="2" * 32, minutos=1)
                await h.recuerdo("la tienda de discos", memory_id="3" * 32)
                conv, provider = conversacion(h, sub)
                await conv.handle("s1", "¿pongo jazz hoy?", now=BASE + timedelta(hours=1))
                req = provider.captured_requests[-1]
                peticiones.append((req.system, [m.content for m in req.messages]))
        assert peticiones[0] == peticiones[1]


# ---------------------------------------------------------------------------
# 10 · Conservación de M1 por la ruta de producción (con lector)
# ---------------------------------------------------------------------------


ESCENAS_M1 = ["grande_y_chico", "sobre_roto", "sin_presupuesto", "puertas_ambiente",
              "puertas_directa", "categoria"]


async def escena_m1(h: Arnes, escena: str) -> tuple[str, AccessIntent, CategoryGeneral | None, int, list[str]]:
    """Datos de una conducta de M1; devuelve consulta, intención, categoría,
    presupuesto y los ids de los recuerdos que coinciden."""
    if escena == "grande_y_chico":
        ids_ = [await h.recuerdo("el jazz " + "largo " * 10, minutos=2),
                await h.recuerdo("el jazz corto", minutos=1)]
        return "jazz", AMBIENTE, None, 20, ids_
    if escena == "sobre_roto":
        roto = await h.recuerdo("el jazz del sabado", minutos=2)
        sano = await h.recuerdo("el jazz del domingo", minutos=1)
        await h.db.execute("UPDATE memories SET content_ciphertext = x'00' WHERE id = ?", (roto,))
        return "jazz", AMBIENTE, None, 1500, [roto, sano]
    if escena == "sin_presupuesto":
        return "jazz", AMBIENTE, None, 3, [await h.recuerdo("el jazz del sabado")]
    if escena in ("puertas_ambiente", "puertas_directa"):
        ids_ = [await h.recuerdo("el jazz cotidiano", minutos=3),
                await h.recuerdo("mi jazz privado", sensitivity=Sensitivity.PRIVATE, minutos=2),
                await h.recuerdo("mi jazz clinico", sensitivity=Sensitivity.HIGHLY_SENSITIVE,
                                 category=CategoryGeneral.SALUD, minutos=1)]
        intent = AMBIENTE if escena == "puertas_ambiente" else AccessIntent.DIRECT_QUERY
        return "jazz", intent, None, 1500, ids_
    ids_ = [await h.recuerdo("el jazz cotidiano", minutos=2),
            await h.recuerdo("mi primo toca jazz", sensitivity=Sensitivity.PERSONAL,
                             category=CategoryGeneral.PERSONAS, minutos=1)]
    return "jazz", AMBIENTE, CategoryGeneral.PERSONAS, 1500, ids_


class TestConservacionDeM1ConLector:
    """Las conductas de M1 (recuerdo grande, sobre roto, sin presupuesto,
    puertas por intención y categoría) dan el MISMO resultado y descifran los
    MISMOS contenidos con el lector compuesto, tanto sin enlaces como con
    enlaces que no deben seguirse (desactualizados, corruptos, ajenos)."""

    @pytest.mark.parametrize("enlaces", ["sin_enlaces", "degradados"])
    @pytest.mark.parametrize("escena", ESCENAS_M1)
    async def test_mismo_resultado_y_mismos_descifrados(self, tmp_path: Path, escena: str, enlaces: str) -> None:
        async with Arnes(tmp_path) as h:
            consulta, intent, categoria, presupuesto, coinciden = await escena_m1(h, escena)
            if enlaces == "degradados":
                for i, mid in enumerate(coinciden):
                    viejo = await h.recuerdo(f"vecino viejo {i}")
                    await h.enlace(mid, viejo, b_version=0, a_version=await h.version(mid))
                    roto = await h.recuerdo(f"vecino roto {i}")
                    lid = await h.enlace(mid, roto, a_version=await h.version(mid))
                    await h.db.execute(
                        "UPDATE memory_links SET payload_ciphertext = x'00' WHERE id = ?", (lid,))
                    ajeno = await h.recuerdo(f"vecino ajeno {i}")
                    await h.enlace(mid, ajeno, payload_owner="ana", a_version=await h.version(mid))
            ctx = MemoryAccessContext(owner_id="max", access_intent=intent, requested_category=categoria)
            resultados = []
            for lector in (None, h.lector):
                svc = MemoryRetrievalService(MemoriesRepo(h.db), h.crypto, DIGEST, max_retrieved=6,
                                             max_retrieval_chars=presupuesto, links=lector)
                h.descifrados.reiniciar()
                got = await svc.retrieve(ctx, consulta)
                resultados.append((got, list(h.descifrados.recuerdos), select_memory_block(got, presupuesto)))
            assert resultados[0] == resultados[1]
            assert all(type(m) is RetrievedMemory for m in resultados[1][0])


# ---------------------------------------------------------------------------
# 11 · Registro: omitir no deja la estructura en claro en los logs
# ---------------------------------------------------------------------------


class TestRegistro:
    async def test_las_omisiones_no_registran_ids_de_recuerdos(self, tmp_path: Path, caplog) -> None:
        async with Arnes(tmp_path) as h:
            a = await h.recuerdo("me gusta el jazz del sabado")
            desactualizado = await h.recuerdo("la tienda de discos")
            privado = await h.recuerdo("mi diagnostico reservado", sensitivity=Sensitivity.PRIVATE)
            roto_extremo = await h.recuerdo("el vinilo rayado")
            inexistente = uuid.uuid4().hex
            await h.enlace(a, desactualizado, b_version=0)
            await h.enlace(a, privado)
            await h.enlace(a, inexistente, b_version=1)
            await h.enlace(a, roto_extremo)
            await h.db.execute("UPDATE memories SET content_ciphertext = x'00' WHERE id = ?", (roto_extremo,))
            integridad = await h.enlace(a, await h.recuerdo("la radio del coche"))
            await h.db.execute("UPDATE memory_links SET payload_ciphertext = x'00' WHERE id = ?", (integridad,))
            caplog.set_level("DEBUG")
            assert ids(await h.recuperar("jazz")) == [a]
            registro = "\n".join(r.getMessage() for r in caplog.records)
            for mid in (a, desactualizado, privado, roto_extremo, inexistente):
                assert mid not in registro
            for palabra in ("private", "privad", "highly", "sensib"):
                assert palabra not in registro.lower()
            # La carga discordante se registra solo por el id del ENLACE.
            assert integridad in registro


class TestComposicion:
    async def test_la_composicion_de_produccion_lee_enlaces_y_la_cli_sigue_aparte(self, tmp_path: Path) -> None:
        from asuna.app import build_memory_stack
        from asuna.config.settings import AsunaSettings

        settings = AsunaSettings(**{  # type: ignore[arg-type]
            "_env_file": None, "master_key": generate_master_key(),
            "paths": {"data_dir": tmp_path / "data", "persona_dir": tmp_path},
        })
        db = Database(settings.paths.db_file)
        try:
            await apply_migrations(db)
            stack = build_memory_stack(settings, db)
            assert stack is not None
            assert isinstance(stack.retrieval._links, LinkExpansionReader)  # noqa: SLF001
            assert stack.retrieval._max == settings.memory_functional.max_retrieved  # noqa: SLF001
            assert isinstance(stack.links, MemoryLinkService)
        finally:
            await db.close()
