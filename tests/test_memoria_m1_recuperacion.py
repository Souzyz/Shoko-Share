"""M1-A · la recuperación no pierde candidatos permitidos.

Hipótesis de Pixel, reproducida aquí con SQLite, repositorios y sobres
cifrados REALES: `MemoryRetrievalService.retrieve()` pedía un cupo de
candidatos a `find_active_by_terms()` (`max_retrieved × 4`) y filtraba
sensibilidad y categoría DESPUÉS. Filas que no pueden recuperarse ocupaban el
cupo y desplazaban a un recuerdo permitido que sí coincidía.

Dos clases de pruebas, que no deben confundirse:

- **Regresiones** (`TestDesplazamiento*`): fallan sobre el padre `b9118ab` y
  pasan con el cambio.
- **Controles** (`TestLoQueNoCambia`): pasan en los dos árboles. Fijan que el
  cambio no descifra filas prohibidas, no rompe el aislamiento por
  propietario, intención ni categoría, no añade un fallback general, y
  conserva el orden total y los límites de resultados y caracteres.

Todo con datos ficticios, clave efímera y base desechable.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from asuna.core.memory.canonicalize import canonicalize, extract_terms
from asuna.core.memory.capability import MemoryCapability
from asuna.core.memory.envelope import MemoryEnvelopeCrypto
from asuna.core.memory.models import (
    AccessIntent,
    CategoryGeneral,
    MemoryAccessContext,
    MemoryClass,
    MemoryEnvelope,
    ProvenanceKind,
    Sensitivity,
)
from asuna.core.memory.retrieval import MemoryRetrievalService
from asuna.core.memory.service import MemoryService
from asuna.core.conversation import ConversationService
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
from asuna.storage.repos.memory_records import MemoryRecordsRepo
from asuna.storage.repos.memory_selections import MemorySelectionsRepo
from asuna.storage.repos.proposal_reservations import ProposalReservationsRepo
from asuna.storage.repos.session_state import SessionStateRepo

BASE = datetime(2026, 7, 22, 16, 0, 0, tzinfo=timezone.utc)
KEY = generate_master_key().encode("ascii")
CRYPTO = FieldCrypto(KEY)
DIGEST = KeyedDigest(KEY)
SOBRE = MemoryEnvelopeCrypto(CRYPTO)

# El cupo del servicio en producción: max_retrieved=6 → 24 candidatos.
MAX_RETRIEVED = 6
CUPO = MAX_RETRIEVED * 4

TERMINO = "orquidea"  # término ficticio y distintivo que comparten todos

PERSONA_FILES = {
    "principios.md": "# Principios\nSoy Shoko.",
    "comunicacion.md": "# Comunicación\nClara.",
    "preferencias.yaml": "idioma:\n  principal: es-MX\n",
    "limites.md": "# Límites\nNo invento.",
}


async def make_db(tmp_path: Path) -> Database:
    db = Database(tmp_path / "asuna.db")
    await apply_migrations(db)
    return db


def retrieval(db: Database, *, max_retrieved: int = MAX_RETRIEVED,
              max_chars: int = 1500) -> MemoryRetrievalService:
    return MemoryRetrievalService(
        MemoriesRepo(db), CRYPTO, DIGEST,
        max_retrieved=max_retrieved, max_retrieval_chars=max_chars,
    )


async def insertar_activo(
    db: Database, *, content: str, sensitivity: Sensitivity,
    category: CategoryGeneral, at: datetime, owner: str = "max",
    memory_class: MemoryClass = MemoryClass.PREFERENCE,
    provenance: ProvenanceKind = ProvenanceKind.EXPLICIT_REQUEST,
    memory_id: str | None = None,
) -> str:
    """Recuerdo ACTIVO con sobre cifrado real, términos HMAC reales y
    marcas de tiempo deterministas. Es lo que `MemoryService` deja tras
    proponer y confirmar, sin pasar por la reserva ni el rate-limit."""
    memory_id = memory_id or uuid.uuid4().hex
    envelope = MemoryEnvelope(
        memory_id=memory_id, owner_id=owner, memory_class=memory_class,
        sensitivity=sensitivity, provenance_kind=provenance,
        provenance_at=at.date().isoformat(), content=content,
    )
    row = MemoryRow(
        id=memory_id, owner_id=owner, status="active",
        **{"class": memory_class.value}, sensitivity=sensitivity.value,
        content_ciphertext=SOBRE.seal(envelope),
        canonical_hmac=DIGEST.digest(
            DOMAIN_CANONICAL, owner, memory_class.value, canonicalize(content)),
        category_general=category.value, created_at=at, updated_at=at,
        confirmed_at=at, row_version=1,
        idempotency_key=f"mem:{owner}:{memory_id}",
    )
    terms = tuple(DIGEST.digest(DOMAIN_SEARCH, owner, "", t)
                  for t in extract_terms(content))
    await MemoriesRepo(db).insert_proposal(row, terms)
    return memory_id


async def bloqueadores_sensibles(db: Database, n: int) -> list[str]:
    """`n` recuerdos highly_sensitive (salud) que coinciden con TERMINO y son
    MÁS RECIENTES que el permitido: van delante en el orden total."""
    ids = []
    for i in range(1, n + 1):
        ids.append(await insertar_activo(
            db, content=f"analisis medico {TERMINO} numero {i} pendiente",
            sensitivity=Sensitivity.HIGHLY_SENSITIVE, category=CategoryGeneral.SALUD,
            memory_class=MemoryClass.LIFE_CONTEXT, at=BASE + timedelta(minutes=i)))
    return ids


async def bloqueadores_de_otra_categoria(db: Database, n: int) -> list[str]:
    """`n` recuerdos everyday/cotidiano (sensibilidad permitida) que coinciden
    con TERMINO y son más recientes que el de la categoría pedida."""
    ids = []
    for i in range(1, n + 1):
        ids.append(await insertar_activo(
            db, content=f"prefiero la {TERMINO} blanca numero {i}",
            sensitivity=Sensitivity.EVERYDAY, category=CategoryGeneral.COTIDIANO,
            at=BASE + timedelta(minutes=i)))
    return ids


async def permitido_cotidiano(db: Database) -> str:
    return await insertar_activo(
        db, content=f"me gusta cuidar la {TERMINO} del balcon",
        sensitivity=Sensitivity.EVERYDAY, category=CategoryGeneral.COTIDIANO,
        at=BASE)


async def permitido_de_personas(db: Database) -> str:
    return await insertar_activo(
        db, content=f"mi vecina Rosa cuida la {TERMINO} cuando viajo",
        sensitivity=Sensitivity.PERSONAL, category=CategoryGeneral.PERSONAS,
        memory_class=MemoryClass.PERSON, at=BASE)


def espiar_descifrados(svc: MemoryRetrievalService) -> list[Sensitivity]:
    """Registra la sensibilidad esperada de CADA apertura de sobre."""
    llamadas: list[Sensitivity] = []
    original = svc._envelope.open  # noqa: SLF001

    def abrir(ciphertext: bytes, **kw):  # noqa: ANN202
        llamadas.append(kw["expected_sensitivity"])
        return original(ciphertext, **kw)

    svc._envelope.open = abrir  # noqa: SLF001
    return llamadas


AMBIENTE = MemoryAccessContext(owner_id="max", access_intent=AccessIntent.AMBIENT)
DIRECTA_PERSONAS = MemoryAccessContext(
    owner_id="max", access_intent=AccessIntent.DIRECT_QUERY,
    requested_category=CategoryGeneral.PERSONAS)


# ---------------------------------------------------------------------------
# REGRESIONES: fallan sobre el padre.
# ---------------------------------------------------------------------------


class TestDesplazamientoPorSensibilidad:
    @pytest.mark.parametrize("n", [CUPO, CUPO + 36])
    async def test_las_prohibidas_no_ocupan_el_cupo_del_permitido(
        self, tmp_path: Path, n: int
    ) -> None:
        db = await make_db(tmp_path)
        try:
            permitido = await permitido_cotidiano(db)
            await bloqueadores_sensibles(db, n)
            got = await retrieval(db).retrieve(AMBIENTE, TERMINO)
            assert [m.memory_id for m in got] == [permitido]
            assert got[0].sensitivity is Sensitivity.EVERYDAY
        finally:
            await db.close()

    async def test_el_permitido_llega_a_la_peticion_real(self, tmp_path: Path) -> None:
        """Por `ConversationService` con proveedor falso: el recuerdo
        desplazado entra en `<datos_de_referencia>` del turno."""
        db, conv, provider = await conversacion(tmp_path)
        try:
            await permitido_cotidiano(db)
            await bloqueadores_sensibles(db, CUPO)
            await conv.handle("s1", f"¿riego hoy la {TERMINO}?", now=BASE + timedelta(hours=1))
            assert provider.call_count == 1
            request = provider.captured_requests[-1]
            joined = "\n".join(m.content for m in request.messages)
            assert "[recuerdos]" in joined
            assert f"cuidar la {TERMINO} del balcon" in joined
            assert "analisis medico" not in joined
            assert "analisis medico" not in request.system
        finally:
            await db.close()


class TestDesplazamientoPorCategoria:
    async def test_otra_categoria_no_ocupa_el_cupo_de_la_pedida(
        self, tmp_path: Path
    ) -> None:
        db = await make_db(tmp_path)
        try:
            objetivo = await permitido_de_personas(db)
            await bloqueadores_de_otra_categoria(db, CUPO)
            got = await retrieval(db).retrieve(DIRECTA_PERSONAS, TERMINO)
            assert [m.memory_id for m in got] == [objetivo]
        finally:
            await db.close()


# ---------------------------------------------------------------------------
# CONTROLES: pasan en los dos árboles.
# ---------------------------------------------------------------------------


class TestLoQueNoCambia:
    async def test_cero_descifrados_de_filas_no_autorizadas(self, tmp_path: Path) -> None:
        db = await make_db(tmp_path)
        try:
            await permitido_cotidiano(db)
            await bloqueadores_sensibles(db, CUPO)
            svc = retrieval(db)
            aperturas = espiar_descifrados(svc)
            await svc.retrieve(AMBIENTE, TERMINO)
            assert all(s in (Sensitivity.EVERYDAY, Sensitivity.PERSONAL)
                       for s in aperturas), aperturas
            assert Sensitivity.HIGHLY_SENSITIVE not in aperturas
        finally:
            await db.close()

    async def test_la_intencion_sigue_gobernando_la_sensibilidad(
        self, tmp_path: Path
    ) -> None:
        db = await make_db(tmp_path)
        try:
            privado = await insertar_activo(
                db, content=f"vivo frente al vivero de la {TERMINO}",
                sensitivity=Sensitivity.PRIVATE, category=CategoryGeneral.UBICACION,
                memory_class=MemoryClass.PRACTICAL_FACT, at=BASE)
            sensibles = await bloqueadores_sensibles(db, 3)
            assert await retrieval(db).retrieve(AMBIENTE, TERMINO) == ()
            directa = MemoryAccessContext(
                owner_id="max", access_intent=AccessIntent.DIRECT_QUERY)
            assert [m.memory_id for m in await retrieval(db).retrieve(directa, TERMINO)] == [privado]
            confirmada = MemoryAccessContext(
                owner_id="max", access_intent=AccessIntent.DIRECT_QUERY_CONFIRMED)
            ids = {m.memory_id for m in await retrieval(db).retrieve(confirmada, TERMINO)}
            assert ids == {privado, *sensibles}
        finally:
            await db.close()

    async def test_aislamiento_por_propietario(self, tmp_path: Path) -> None:
        db = await make_db(tmp_path)
        try:
            de_max = await permitido_cotidiano(db)
            de_ana = [await insertar_activo(
                db, owner="ana", content=f"la {TERMINO} de ana numero {i}",
                sensitivity=Sensitivity.EVERYDAY, category=CategoryGeneral.COTIDIANO,
                at=BASE + timedelta(minutes=i)) for i in range(1, 4)]
            assert [m.memory_id for m in await retrieval(db).retrieve(AMBIENTE, TERMINO)] == [de_max]
            ana = MemoryAccessContext(owner_id="ana", access_intent=AccessIntent.AMBIENT)
            assert {m.memory_id for m in await retrieval(db).retrieve(ana, TERMINO)} == set(de_ana)
        finally:
            await db.close()

    async def test_la_categoria_pedida_aisla(self, tmp_path: Path) -> None:
        db = await make_db(tmp_path)
        try:
            objetivo = await permitido_de_personas(db)
            await bloqueadores_de_otra_categoria(db, 3)  # dentro del cupo
            got = await retrieval(db).retrieve(DIRECTA_PERSONAS, TERMINO)
            assert [m.memory_id for m in got] == [objetivo]
            assert all(m.memory_class is MemoryClass.PERSON for m in got)
        finally:
            await db.close()

    async def test_sin_coincidencia_vacio_sin_fallback(self, tmp_path: Path) -> None:
        db = await make_db(tmp_path)
        try:
            await permitido_cotidiano(db)
            await bloqueadores_de_otra_categoria(db, 5)
            assert await retrieval(db).retrieve(AMBIENTE, "elefante") == ()
            assert await retrieval(db).retrieve(AMBIENTE, "") == ()
        finally:
            await db.close()

    async def test_orden_total_estable_ante_empates(self, tmp_path: Path) -> None:
        """Mismos aciertos y misma `updated_at`: decide `id` ascendente."""
        db = await make_db(tmp_path)
        try:
            for letra in ("e", "c", "a", "d", "b"):
                await insertar_activo(
                    db, memory_id=f"m-{letra}",
                    content=f"la {TERMINO} {letra} del pasillo",
                    sensitivity=Sensitivity.EVERYDAY,
                    category=CategoryGeneral.COTIDIANO, at=BASE)
            reciente = await insertar_activo(
                db, memory_id="m-z", content=f"la {TERMINO} recien comprada",
                sensitivity=Sensitivity.EVERYDAY, category=CategoryGeneral.COTIDIANO,
                at=BASE + timedelta(minutes=1))
            got = await retrieval(db).retrieve(AMBIENTE, TERMINO)
            assert [m.memory_id for m in got] == [reciente, "m-a", "m-b", "m-c", "m-d", "m-e"]
        finally:
            await db.close()

    async def test_mas_aciertos_va_primero(self, tmp_path: Path) -> None:
        db = await make_db(tmp_path)
        try:
            un_acierto = await insertar_activo(
                db, content=f"la {TERMINO} necesita sombra",
                sensitivity=Sensitivity.EVERYDAY, category=CategoryGeneral.COTIDIANO,
                at=BASE + timedelta(minutes=5))
            dos_aciertos = await insertar_activo(
                db, content=f"la {TERMINO} del balcon necesita riego",
                sensitivity=Sensitivity.EVERYDAY, category=CategoryGeneral.COTIDIANO,
                at=BASE)
            got = await retrieval(db).retrieve(AMBIENTE, f"{TERMINO} balcon")
            assert [m.memory_id for m in got] == [dos_aciertos, un_acierto]
        finally:
            await db.close()

    async def test_limite_de_resultados_se_conserva(self, tmp_path: Path) -> None:
        db = await make_db(tmp_path)
        try:
            ids = await bloqueadores_de_otra_categoria(db, 10)  # todas permitidas
            got = await retrieval(db).retrieve(AMBIENTE, TERMINO)
            assert len(got) == MAX_RETRIEVED
            # Las seis más recientes, en orden.
            assert [m.memory_id for m in got] == list(reversed(ids))[:MAX_RETRIEVED]
        finally:
            await db.close()

    async def test_presupuesto_de_caracteres_se_conserva(self, tmp_path: Path) -> None:
        db = await make_db(tmp_path)
        try:
            for i in range(3):
                await insertar_activo(
                    db, content=f"la {TERMINO} numero {i} mide cuarenta letras",
                    sensitivity=Sensitivity.EVERYDAY, category=CategoryGeneral.COTIDIANO,
                    at=BASE + timedelta(minutes=i))
            got = await retrieval(db, max_chars=60).retrieve(AMBIENTE, TERMINO)
            assert len(got) == 1
            assert sum(len(m.content) for m in got) <= 60
        finally:
            await db.close()

    async def test_una_fila_con_ligado_roto_se_omite_sin_exponerse(
        self, tmp_path: Path
    ) -> None:
        db = await make_db(tmp_path)
        try:
            sano = await permitido_cotidiano(db)
            roto = await insertar_activo(
                db, content=f"la {TERMINO} con el sobre alterado",
                sensitivity=Sensitivity.EVERYDAY, category=CategoryGeneral.COTIDIANO,
                at=BASE + timedelta(minutes=1))
            # Se altera la columna en claro: el sobre ya no corresponde.
            await db.execute(
                "UPDATE memories SET sensitivity = 'personal' WHERE id = ?", (roto,))
            got = await retrieval(db).retrieve(AMBIENTE, TERMINO)
            assert [m.memory_id for m in got] == [sano]
        finally:
            await db.close()


# ---------------------------------------------------------------------------
# Arnés de conversación real (proveedor falso que captura la petición).
# ---------------------------------------------------------------------------


class Clock:
    def __init__(self, m: datetime) -> None:
        self.m = m

    def __call__(self) -> datetime:
        return self.m


async def conversacion(tmp_path: Path):
    persona = tmp_path / "persona"
    persona.mkdir()
    for n, c in PERSONA_FILES.items():
        (persona / n).write_text(c, encoding="utf-8")
    db = await make_db(tmp_path)
    svc = MemoryService(
        MemoriesRepo(db), MemoryExclusionsRepo(db),
        ProposalReservationsRepo(db), CRYPTO, DIGEST, owner_id="max",
        selections=MemorySelectionsRepo(db), clock=Clock(BASE),
    )
    provider = FakeProvider(capture_requests=True)
    conv = ConversationService(
        persona_loader=PersonaLoader(persona),
        session=SessionService(SessionStateRepo(db)),
        working_memory=WorkingMemoryService(MemoryRecordsRepo(db), ttl_hours=36),
        gateway=LLMGateway(provider),
        scope_guard=ScopeGuard(),
        memories=MemoryCapability(svc, "max"),
        memory_retrieval=retrieval(db),
        cutoff_repo=ContextCutoffRepo(db),
        owner_id="max",
    )
    return db, conv, provider
