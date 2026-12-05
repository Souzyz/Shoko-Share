"""M2-B1 · `MemoryLinkService`: proponer, confirmar, rechazar, listar,
desvincular y reconfirmar enlaces `relacionado_con` entre recuerdos activos
del mismo propietario, con reservas, TTL, rate-limit y evidencia del núcleo.

Aceptación fijada antes del producto. P2: solo `everyday` y `personal`.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from asuna.core.memory.links import MemoryLinkService, link_endpoint_digest
from asuna.core.memory.models import (
    DuplicateLinkError,
    LinkEndpointUnavailableError,
    LinkNotFoundError,
    MemoryActionKind,
    MemoryCandidate,
    MemoryClass,
    MemoryLinkEnvelope,
    PendingProposalExistsError,
    ProposalRateLimitedError,
    ProvenanceKind,
    SelfLinkError,
)
from asuna.core.memory.service import MemoryService
from asuna.security.crypto import FieldCrypto
from asuna.security.keyed_digest import KeyedDigest
from asuna.security.secrets import generate_master_key
from asuna.storage.db import Database
from asuna.storage.migrations_runner import apply_migrations
from asuna.storage.repos.memories import MemoriesRepo
from asuna.storage.repos.memory_exclusions import MemoryExclusionsRepo
from asuna.storage.repos.memory_links import MemoryLinksRepo
from asuna.storage.repos.memory_selections import MemorySelectionsRepo
from asuna.storage.repos.proposal_reservations import ProposalReservationsRepo

NOW = datetime(2026, 7, 22, 16, 0, 0, tzinfo=timezone.utc)
KEY = generate_master_key().encode("ascii")
SECRETO = "TRAMPA-ENLACE-PRIVADA"


class Clock:
    def __init__(self, m: datetime) -> None:
        self.m = m

    def __call__(self) -> datetime:
        return self.m

    def advance(self, **k: int) -> None:
        self.m = self.m + timedelta(**k)


class Arnes:
    def __init__(self, tmp_path: Path) -> None:
        self.db = Database(tmp_path / "asuna.db")
        self.clock = Clock(NOW)
        self.crypto, self.digest = FieldCrypto(KEY), KeyedDigest(KEY)
        self.memorias = MemoryService(
            MemoriesRepo(self.db), MemoryExclusionsRepo(self.db), ProposalReservationsRepo(self.db),
            self.crypto, self.digest, owner_id="max", selections=MemorySelectionsRepo(self.db),
            clock=self.clock, max_proposals_per_hour=100)
        self.enlaces = MemoryLinkService(
            MemoryLinksRepo(self.db), MemoriesRepo(self.db), ProposalReservationsRepo(self.db),
            self.crypto, self.digest, owner_id="max", clock=self.clock, max_proposals_per_hour=100)

    async def __aenter__(self) -> "Arnes":
        await apply_migrations(self.db)
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.db.close()

    async def recuerdo(self, content: str, clase: MemoryClass = MemoryClass.PREFERENCE,
                       session: str | None = None) -> str:
        session = session or f"seed-{content[:12]}-{self.clock().isoformat()}"
        await self.memorias.propose(session, MemoryCandidate(
            content=content, memory_class=clase, provenance_kind=ProvenanceKind.EXPLICIT_REQUEST))
        r = await self.memorias.confirm(session)
        if r.kind == "reinforced_needed":
            r = await self.memorias.confirm(session)
        return r.view.id

    async def enlazar(self, a: str, b: str, session: str = "s1") -> str:
        out = await self.enlaces.propose(session, a, b)
        r = await self.enlaces.confirm(session)
        assert r.kind == "activated", r.kind
        return out.link_id

    async def fila(self, mid: str):  # noqa: ANN201
        return await self.db.fetch_one("SELECT * FROM memories WHERE id = ?", (mid,))


# --- proponer ------------------------------------------------------------------


class TestProponer:
    async def test_vista_previa_con_versiones_exactas(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b = await h.recuerdo("me gusta el jazz"), await h.recuerdo("odio madrugar")
            out = await h.enlaces.propose("s1", a, b)
            assert out.a_id == a and out.b_id == b
            assert any("me gusta el jazz" in l for l in out.preview_lines)
            assert any("odio madrugar" in l for l in out.preview_lines)
            fila = await h.db.fetch_one("SELECT * FROM memory_links WHERE id = ?", (out.link_id,))
            assert fila["status"] == "proposed" and fila["session_id"] == "s1"
            carga = h.enlaces.open_payload(fila)
            assert (carga.a_id, carga.a_version, carga.b_id, carga.b_version) == (a, 1, b, 1)
            assert carga.provenance_kind is ProvenanceKind.EXPLICIT_REQUEST

    async def test_autoenlace_y_duplicado(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b = await h.recuerdo("uno"), await h.recuerdo("dos")
            with pytest.raises(SelfLinkError):
                await h.enlaces.propose("s1", a, a)
            await h.enlazar(a, b)
            with pytest.raises(DuplicateLinkError):
                await h.enlaces.propose("s2", b, a)

    async def test_extremo_prohibido_e_inexistente_son_indistinguibles(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a = await h.recuerdo("cotidiano")
            privado = await h.recuerdo(f"vivo en la calle {SECRETO} 100", MemoryClass.PRACTICAL_FACT)
            muy = await h.recuerdo(f"me mandaron estudios de tiroides {SECRETO}", MemoryClass.LIFE_CONTEXT)
            mensajes = set()
            for extremo in (privado, muy, "no-existe"):
                with pytest.raises(LinkEndpointUnavailableError) as e:
                    await h.enlaces.propose("s1", a, extremo)
                mensajes.add(str(e.value))
            assert len(mensajes) == 1 and SECRETO not in next(iter(mensajes))
            assert (await h.db.fetch_one("SELECT COUNT(*) AS n FROM memory_links"))["n"] == 0
            assert await ProposalReservationsRepo(h.db).active_domain("max", "s1", NOW) is None

    async def test_sobre_roto_no_deja_propuesta_confirmable(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b = await h.recuerdo("a sano"), await h.recuerdo("b roto")
            await h.db.execute("UPDATE memories SET content_ciphertext = x'00' WHERE id = ?", (b,))
            antes = await h.fila(a)
            with pytest.raises(Exception):  # noqa: B017  el sobre no abre: error de dominio, sin contenido
                await h.enlaces.propose("s1", a, b)
            assert (await h.db.fetch_one("SELECT COUNT(*) AS n FROM memory_links"))["n"] == 0
            assert (await h.enlaces.confirm("s1")).kind == "no_proposal"
            assert (await h.fila(a))["content_ciphertext"] == antes["content_ciphertext"]

    async def test_reserva_global_compartida_con_recuerdos_y_recordatorios(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b = await h.recuerdo("a"), await h.recuerdo("b")
            await h.enlaces.propose("s1", a, b)
            with pytest.raises(PendingProposalExistsError):
                await h.memorias.propose("s1", MemoryCandidate(
                    content="otro recuerdo", memory_class=MemoryClass.PREFERENCE,
                    provenance_kind=ProvenanceKind.EXPLICIT_REQUEST))
            reservas = ProposalReservationsRepo(h.db)
            assert await reservas.reserve("max", "s1", "reminder", "r1", NOW,
                                          NOW + timedelta(minutes=10), lambda conn: None) is False
            assert await reservas.active_domain("max", "s1", NOW) == "memory"
            # En sentido contrario: una propuesta de recuerdo bloquea la de enlace.
            await h.memorias.propose("s2", MemoryCandidate(
                content="recuerdo en s2", memory_class=MemoryClass.PREFERENCE,
                provenance_kind=ProvenanceKind.EXPLICIT_REQUEST))
            with pytest.raises(PendingProposalExistsError):
                await h.enlaces.propose("s2", a, b)

    async def test_rate_limit_compartido(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            h.enlaces = MemoryLinkService(
                MemoryLinksRepo(h.db), MemoriesRepo(h.db), ProposalReservationsRepo(h.db),
                h.crypto, h.digest, owner_id="max", clock=h.clock, max_proposals_per_hour=2)
            a, b, c = await h.recuerdo("a"), await h.recuerdo("b"), await h.recuerdo("c")
            # Sembrar los recuerdos ya consumió propuestas mostradas: es el
            # MISMO contador que las de recuerdos. Se deja pasar la hora.
            h.clock.advance(hours=1, minutes=1)
            await h.enlaces.propose("s1", a, b)
            await h.enlaces.propose("s2", b, c)
            with pytest.raises(ProposalRateLimitedError):
                await h.enlaces.propose("s3", a, c)
            # Y una propuesta de RECUERDO también cuenta contra el mismo límite.
            with pytest.raises(ProposalRateLimitedError):
                await MemoryService(
                    MemoriesRepo(h.db), MemoryExclusionsRepo(h.db), ProposalReservationsRepo(h.db),
                    h.crypto, h.digest, owner_id="max", clock=h.clock, max_proposals_per_hour=2,
                ).propose("s4", MemoryCandidate(
                    content="otro recuerdo", memory_class=MemoryClass.PREFERENCE,
                    provenance_kind=ProvenanceKind.EXPLICIT_REQUEST))
            h.clock.advance(hours=1, minutes=1)
            await h.enlaces.propose("s3", a, c)


# --- confirmar y rechazar -------------------------------------------------------


class TestConfirmar:
    async def test_activa_con_evidencia_y_libera_la_reserva(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b = await h.recuerdo("a"), await h.recuerdo("b")
            out = await h.enlaces.propose("s1", a, b)
            r = await h.enlaces.confirm("s1")
            assert r.kind == "activated"
            assert r.evidence.action_kind is MemoryActionKind.LINK_SAVED
            assert r.evidence.action_id == out.link_id and r.evidence.status == "ok"
            assert r.view.vigente is True and r.view.link_id == out.link_id
            assert await ProposalReservationsRepo(h.db).active_domain("max", "s1", NOW) is None
            assert (await h.enlaces.confirm("s1")).kind == "no_proposal"

    async def test_expirada_cambiado_y_desaparecido_sin_efectos_parciales(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b = await h.recuerdo("Leo cumple el 15"), await h.recuerdo("regalo para Leo")
            await h.enlaces.propose("s1", a, b)
            h.clock.advance(minutes=11)
            assert (await h.enlaces.confirm("s1")).kind == "expired"
            assert (await h.db.fetch_one("SELECT COUNT(*) AS n FROM memory_links"))["n"] == 0
            assert await ProposalReservationsRepo(h.db).active_domain("max", "s1", h.clock()) is None

            await h.enlaces.propose("s1", a, b)
            await h.memorias.propose_correction("sc", a, "Leo cumple el 16")
            await h.memorias.confirm("sc")
            assert (await h.enlaces.confirm("s1")).kind == "endpoint_changed"
            assert (await h.db.fetch_one("SELECT COUNT(*) AS n FROM memory_links"))["n"] == 0

            await h.enlaces.propose("s1", a, b)
            # Desaparece por FUERA del producto (p. ej. una restauración): la
            # confirmación lo detecta y no activa nada.
            await h.db.execute("DELETE FROM memories WHERE id = ?", (b,))
            assert (await h.enlaces.confirm("s1")).kind == "endpoint_gone"
            assert (await h.db.fetch_one("SELECT COUNT(*) AS n FROM memory_links"))["n"] == 0
            assert await ProposalReservationsRepo(h.db).active_domain("max", "s1", h.clock()) is None
            # Por el PRODUCTO: olvidar un extremo retira también la propuesta
            # pendiente y libera su reserva, en la misma transacción del olvido.
            c = await h.recuerdo("c")
            await h.enlaces.propose("s1", a, c)
            await h.memorias.forget_by_id(c)
            assert (await h.db.fetch_one("SELECT COUNT(*) AS n FROM memory_links"))["n"] == 0
            assert await ProposalReservationsRepo(h.db).active_domain("max", "s1", h.clock()) is None
            assert (await h.enlaces.confirm("s1")).kind == "no_proposal"

    async def test_concurrencia_del_mismo_par(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b = await h.recuerdo("a"), await h.recuerdo("b")
            await h.enlaces.propose("s1", a, b)
            await h.enlaces.propose("s2", b, a)
            assert (await h.enlaces.confirm("s1")).kind == "activated"
            assert (await h.enlaces.confirm("s2")).kind == "already_exists"
            assert (await h.db.fetch_one("SELECT COUNT(*) AS n FROM memory_links WHERE status='active'"))["n"] == 1
            assert (await h.db.fetch_one("SELECT COUNT(*) AS n FROM memory_links"))["n"] == 1

    async def test_un_error_que_no_es_duplicidad_no_se_etiqueta_como_ya_existe(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b = await h.recuerdo("a"), await h.recuerdo("b")
            out = await h.enlaces.propose("s1", a, b)
            # La propuesta cambia por debajo ENTRE la lectura y la activación
            # (otra versión de fila): CAS perdido, que no es «ya existe».
            repo = h.enlaces._links  # noqa: SLF001
            leer = repo.find_proposal_by_session

            async def lectura_obsoleta(owner: str, session: str):  # noqa: ANN202
                fila = await leer(owner, session)
                await h.db.execute("UPDATE memory_links SET row_version = row_version + 1 WHERE id = ?",
                                   (out.link_id,))
                return fila

            repo.find_proposal_by_session = lectura_obsoleta
            r = await h.enlaces.confirm("s1")
            assert r.kind == "no_proposal"
            assert (await h.db.fetch_one("SELECT COUNT(*) AS n FROM memory_links WHERE status='active'"))["n"] == 0

    async def test_par_indexado_alterado_no_se_activa(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b, c = await h.recuerdo("a"), await h.recuerdo("b"), await h.recuerdo("c")
            out = await h.enlaces.propose("s1", a, b)
            low, high = h.enlaces.pair_of(a, c)
            await h.db.execute("UPDATE memory_links SET endpoint_low = ?, endpoint_high = ? WHERE id = ?",
                               (low, high, out.link_id))
            assert (await h.enlaces.confirm("s1")).kind == "discordant"
            fila = await h.db.fetch_one("SELECT status FROM memory_links WHERE id = ?", (out.link_id,))
            assert fila["status"] == "proposed"  # ni activada ni «reparada»

    async def test_rechazar_borra_la_propuesta_y_libera(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b = await h.recuerdo("a"), await h.recuerdo("b")
            await h.enlaces.propose("s1", a, b)
            assert await h.enlaces.reject("s1") is True
            assert await h.enlaces.reject("s1") is False
            assert (await h.db.fetch_one("SELECT COUNT(*) AS n FROM memory_links"))["n"] == 0
            assert await ProposalReservationsRepo(h.db).active_domain("max", "s1", NOW) is None


# --- listar, vigencia y reconfirmar --------------------------------------------


class TestListarYVigencia:
    async def test_listado_acotado_con_extremos_y_orden_estable(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            ms = [await h.recuerdo(f"recuerdo {i}") for i in range(4)]
            ids = []
            for i in range(3):
                ids.append(await h.enlazar(ms[i], ms[i + 1], session=f"s{i}"))
                h.clock.advance(minutes=1)
            pagina = await h.enlaces.list(limit=2)
            assert [v.link_id for v in pagina.views] == list(reversed(ids))[:2]
            assert pagina.next is not None
            resto = await h.enlaces.list(limit=2, after=pagina.next)
            assert [v.link_id for v in resto.views] == list(reversed(ids))[2:]
            v = pagina.views[0]
            assert v.vigente is True and v.kind.value == "relacionado_con"
            assert {v.a.memory_id, v.b.memory_id} == {ms[2], ms[3]}
            assert {v.a.label, v.b.label} == {"recuerdo 2", "recuerdo 3"}

    async def test_un_extremo_corregido_deja_el_enlace_desactualizado(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b = await h.recuerdo("Leo cumple el 15"), await h.recuerdo("regalo para Leo")
            lid = await h.enlazar(a, b)
            await h.memorias.propose_correction("sc", a, "Leo cumple el 16")
            await h.memorias.confirm("sc")
            v = (await h.enlaces.list()).views[0]
            assert v.link_id == lid and v.vigente is False
            assert v.motivo == "extremo_cambiado"
            assert {v.a.label, v.b.label} == {"Leo cumple el 16", "regalo para Leo"}  # lo VIGENTE, no lo viejo
            # Reconfirmar exige revisar los dos extremos y confirmar de nuevo.
            out = await h.enlaces.propose_reconfirmation("s1", lid)
            assert any("Leo cumple el 16" in l for l in out.preview_lines)
            assert any("regalo para Leo" in l for l in out.preview_lines)
            r = await h.enlaces.confirm("s1")
            assert r.kind == "reconfirmed" and r.view.vigente is True
            assert (await h.db.fetch_one("SELECT COUNT(*) AS n FROM memory_links"))["n"] == 1
            assert (await h.enlaces.list()).views[0].vigente is True

    async def test_un_extremo_que_ya_no_es_revelable_no_se_revela(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b = await h.recuerdo("cotidiano"), await h.recuerdo("dirección de casa")
            lid = await h.enlazar(a, b)
            # b se corrige a algo privado (ubicación): versión nueva y sensibilidad nueva.
            await h.memorias.propose_correction("sc", b, f"vivo en la calle {SECRETO} 100")
            r = await h.memorias.confirm("sc")
            if r.kind == "reinforced_needed":
                await h.memorias.confirm("sc")
            v = (await h.enlaces.list()).views[0]
            assert v.link_id == lid and v.vigente is False
            etiquetas = {v.a.label, v.b.label}
            assert "cotidiano" in etiquetas and all(SECRETO not in e for e in etiquetas)
            assert v.b.label == "(privado)" or v.a.label == "(privado)"
            with pytest.raises(LinkEndpointUnavailableError):
                await h.enlaces.propose_reconfirmation("s1", lid)

    async def test_desvincular_con_evidencia(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b = await h.recuerdo("a"), await h.recuerdo("b")
            lid = await h.enlazar(a, b)
            ev = await h.enlaces.unlink(lid)
            assert ev.action_kind is MemoryActionKind.LINK_REMOVED and ev.action_id == lid
            assert (await h.enlaces.list()).views == ()
            with pytest.raises(LinkNotFoundError):
                await h.enlaces.unlink(lid)
            # Y los recuerdos siguen ahí.
            assert await h.fila(a) is not None and await h.fila(b) is not None

    async def test_el_listado_no_descifra_toda_la_coleccion(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            ms = [await h.recuerdo(f"r{i}") for i in range(10)]
            for i in range(9):
                await h.enlazar(ms[i], ms[i + 1], session=f"s{i}")
            aperturas = []
            original = h.enlaces._envelope.open  # noqa: SLF001

            def abrir(ciphertext, **kw):  # noqa: ANN001, ANN202
                aperturas.append(kw["expected_memory_id"])
                return original(ciphertext, **kw)

            h.enlaces._envelope.open = abrir  # noqa: SLF001
            pagina = await h.enlaces.list(limit=3)
            assert len(pagina.views) == 3
            assert len(aperturas) <= 6  # como mucho dos sobres por enlace listado


# --- olvido, invariantes y privacidad -------------------------------------------


class TestOlvidoEInvariantes:
    async def test_olvido_individual_por_el_servicio_retira_enlaces(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            x, y, z = [await h.recuerdo(t) for t in ("x", "y", "z")]
            await h.enlazar(x, y, "s1")
            queda = await h.enlazar(y, z, "s2")
            await h.memorias.forget_by_id(x)
            assert [v.link_id for v in (await h.enlaces.list()).views] == [queda]

    async def test_olvido_colectivo_por_categoria_y_periodo(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            p1 = await h.recuerdo("mi vecina Rosa es amable", MemoryClass.PERSON)
            p2 = await h.recuerdo("mi primo Juan vive lejos", MemoryClass.PERSON)
            c1, c2 = await h.recuerdo("café sin azúcar"), await h.recuerdo("odio madrugar")
            await h.enlazar(p1, c1, "s1")
            await h.enlazar(p2, c2, "s2")
            queda = await h.enlazar(c1, c2, "s3")
            from asuna.core.memory.models import CategoryGeneral  # noqa: PLC0415
            assert await h.memorias.forget_category(CategoryGeneral.PERSONAS) == 2
            assert [v.link_id for v in (await h.enlaces.list()).views] == [queda]
            assert await h.memorias.forget_period(NOW - timedelta(days=1), NOW + timedelta(days=1)) == 2
            assert (await h.enlaces.list()).views == ()

    async def test_relacionar_no_modifica_contenido_ni_procedencia(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b = await h.recuerdo("a"), await h.recuerdo("b")
            antes = {m: await h.fila(m) for m in (a, b)}
            await h.enlazar(a, b)
            for m, f in antes.items():
                ahora = await h.fila(m)
                assert (ahora["content_ciphertext"], ahora["row_version"], ahora["updated_at"]) == (
                    f["content_ciphertext"], f["row_version"], f["updated_at"])

    async def test_modelos_errores_y_logs_sin_contenido(self, tmp_path: Path, caplog) -> None:
        async with Arnes(tmp_path) as h:
            caplog.set_level(logging.DEBUG, logger="asuna")
            a = await h.recuerdo(f"secreto cotidiano {SECRETO}")
            b = await h.recuerdo("otro recuerdo")
            lid = await h.enlazar(a, b)
            v = (await h.enlaces.list()).views[0]
            assert SECRETO in v.a.label or SECRETO in v.b.label  # la vista sí lleva la etiqueta
            assert SECRETO not in repr(v) and SECRETO not in str(v)
            assert SECRETO not in repr(v.a) and SECRETO not in repr(v.b)
            fila = await h.db.fetch_one("SELECT * FROM memory_links WHERE id = ?", (lid,))
            carga = h.enlaces.open_payload(fila)
            assert isinstance(carga, MemoryLinkEnvelope) and SECRETO not in repr(carga)
            assert SECRETO not in fila["payload_ciphertext"].decode("latin-1")
            with pytest.raises(LinkNotFoundError) as e:
                await h.enlaces.unlink("no-existe")
            assert SECRETO not in str(e.value)
            assert SECRETO not in caplog.text
            assert link_endpoint_digest(h.digest, "max", a) != link_endpoint_digest(h.digest, "max", b)
