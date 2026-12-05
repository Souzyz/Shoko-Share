"""M2-B1 · correctivo: intercalaciones que las pruebas anteriores no cubrían.

Tres defectos reproducidos por Pixel sobre `614b302`, fijados aquí ANTES del
arreglo con compuertas deterministas (envoltorios que ejecutan la otra
operación en el punto exacto, sin esperas):

1. Una propuesta que se inserta DESPUÉS de que el olvido o una corrección
   invalidante ganaran: no debe quedar propuesta, reserva ni evento de
   propuesta mostrada, ni devolverse una vista previa.
2. Una confirmación REALIZADA seguida de un olvido inmediato: la respuesta
   distingue la operación hecha de su estado posterior y no depende de que
   la fila siga existiendo para emitir la evidencia.
3. Una reconfirmación que resellaba un enlace objetivo con carga
   discordante. La alteración se simula en el almacenamiento: no es una vía
   de ataque accesible al usuario.

Regresiones (`TestPropuestaTardia`, `TestConfirmacionYEstadoPosterior`,
`TestObjetivoAutenticado`) y controles (`TestControles`), separados.
Datos ficticios, clave efímera, bases desechables.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from asuna.config.settings import AsunaSettings
from asuna.core.memory.links import ENDPOINT_UNAVAILABLE_MESSAGE, MemoryLinkService
from asuna.core.memory.models import (
    CategoryGeneral,
    LinkEndpointUnavailableError,
    LinkIntegrityError,
    LinkNotFoundError,
    MemoryActionKind,
    MemoryCandidate,
    MemoryClass,
    MemoryConflictError,
    ProvenanceKind,
)
from asuna.core.memory.service import MemoryService
from asuna.interfaces.cli.main import run_memories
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
KEY_TXT = generate_master_key()
KEY = KEY_TXT.encode("ascii")


class Clock:
    def __init__(self, m: datetime) -> None:
        self.m = m

    def __call__(self) -> datetime:
        return self.m


class Arnes:
    def __init__(self, tmp_path: Path) -> None:
        self.db = Database(tmp_path / "asuna.db")
        self.clock = Clock(NOW)
        crypto, digest = FieldCrypto(KEY), KeyedDigest(KEY)
        self.memorias = MemoryService(
            MemoriesRepo(self.db), MemoryExclusionsRepo(self.db), ProposalReservationsRepo(self.db),
            crypto, digest, owner_id="max", selections=MemorySelectionsRepo(self.db),
            clock=self.clock, max_proposals_per_hour=100)
        self.enlaces = MemoryLinkService(
            MemoryLinksRepo(self.db), MemoriesRepo(self.db), ProposalReservationsRepo(self.db),
            crypto, digest, owner_id="max", clock=self.clock, max_proposals_per_hour=100)

    async def __aenter__(self) -> "Arnes":
        await apply_migrations(self.db)
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.db.close()

    async def recuerdo(self, content: str, clase: MemoryClass = MemoryClass.PREFERENCE) -> str:
        session = f"seed-{content[:16]}"
        await self.memorias.propose(session, MemoryCandidate(
            content=content, memory_class=clase, provenance_kind=ProvenanceKind.EXPLICIT_REQUEST))
        r = await self.memorias.confirm(session)
        if r.kind == "reinforced_needed":
            r = await self.memorias.confirm(session)
        return r.view.id

    async def corregir(self, memory_id: str, nuevo: str, session: str = "sc") -> None:
        await self.memorias.propose_correction(session, memory_id, nuevo)
        r = await self.memorias.confirm(session)
        if r.kind == "reinforced_needed":
            await self.memorias.confirm(session)

    async def enlazar(self, a: str, b: str, session: str = "s0") -> str:
        out = await self.enlaces.propose(session, a, b)
        assert (await self.enlaces.confirm(session)).kind == "activated"
        return out.link_id

    async def contar(self, sql: str, *params: object) -> int:
        return int((await self.db.fetch_one(sql, params))["n"])

    async def residuos(self, session: str) -> dict[str, int]:
        """Lo que una propuesta rechazada NO debe dejar."""
        return {
            "propuestas": await self.contar(
                "SELECT COUNT(*) AS n FROM memory_links WHERE status = 'proposed'"),
            "reservas": await self.contar(
                "SELECT COUNT(*) AS n FROM proposal_reservations WHERE owner_id = 'max'"
                " AND session_id = ?", session),
            "mostradas": await self.contar(
                "SELECT COUNT(*) AS n FROM proposal_shown_events WHERE owner_id = 'max'"),
        }


def antes_de_reservar(h: Arnes, accion) -> None:  # noqa: ANN001
    """Compuerta: la otra operación termina ANTES de la transacción que
    reserva e inserta la propuesta, cuando el servicio ya leyó los extremos
    y preparó la vista previa."""
    original = h.enlaces._reserve_proposal  # noqa: SLF001

    async def compuerta(*args: object, **kwargs: object):  # noqa: ANN202
        await accion()
        return await original(*args, **kwargs)

    h.enlaces._reserve_proposal = compuerta  # noqa: SLF001


def despues_de(h: Arnes, metodo: str, accion) -> None:  # noqa: ANN001
    """Compuerta: la otra operación ocurre DESPUÉS de que la transacción del
    repositorio terminó, antes de devolver el control al servicio."""
    repo = h.enlaces._links  # noqa: SLF001
    original = getattr(repo, metodo)

    async def compuerta(*args: object, **kwargs: object):  # noqa: ANN202
        resultado = await original(*args, **kwargs)
        await accion()
        return resultado

    setattr(repo, metodo, compuerta)


def antes_de(h: Arnes, metodo: str, accion) -> None:  # noqa: ANN001
    """Compuerta: la otra operación ocurre justo ANTES de la transacción del
    repositorio, cuando el servicio ya validó lo que va a escribir."""
    repo = h.enlaces._links  # noqa: SLF001
    original = getattr(repo, metodo)

    async def compuerta(*args: object, **kwargs: object):  # noqa: ANN202
        await accion()
        return await original(*args, **kwargs)

    setattr(repo, metodo, compuerta)


# ---------------------------------------------------------------------------
# 1 · Propuesta tardía: la inserción comprueba lo que respalda la vista previa
# ---------------------------------------------------------------------------


class TestPropuestaTardia:
    async def test_creacion_tras_olvido_individual(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b = await h.recuerdo("me gusta el jazz"), await h.recuerdo("odio madrugar")
            antes = await h.residuos("s1")
            antes_de_reservar(h, lambda: h.memorias.forget_by_id(a))
            with pytest.raises(LinkEndpointUnavailableError) as error:
                await h.enlaces.propose("s1", a, b)
            assert str(error.value) == ENDPOINT_UNAVAILABLE_MESSAGE
            assert await h.residuos("s1") == antes
            assert (await h.enlaces.confirm("s1")).kind == "no_proposal"

    @pytest.mark.parametrize("colectivo", ["categoria", "periodo"])
    async def test_creacion_tras_olvido_colectivo(self, tmp_path: Path, colectivo: str) -> None:
        async with Arnes(tmp_path) as h:
            a = await h.recuerdo("mi vecina Rosa es amable", MemoryClass.PERSON)
            b = await h.recuerdo("odio madrugar")
            antes = await h.residuos("s1")
            if colectivo == "categoria":
                accion = lambda: h.memorias.forget_category(CategoryGeneral.PERSONAS)  # noqa: E731
            else:
                accion = lambda: h.memorias.forget_period(  # noqa: E731
                    NOW - timedelta(days=1), NOW + timedelta(days=1))
            antes_de_reservar(h, accion)
            with pytest.raises(LinkEndpointUnavailableError):
                await h.enlaces.propose("s1", a, b)
            assert await h.residuos("s1") == antes

    async def test_creacion_tras_correccion(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b = await h.recuerdo("Leo cumple el 15"), await h.recuerdo("regalo para Leo")
            antes = await h.residuos("s1")
            antes_de_reservar(h, lambda: h.corregir(a, "Leo cumple el 16"))
            with pytest.raises(MemoryConflictError):
                await h.enlaces.propose("s1", a, b)
            assert await h.residuos("s1") == {**antes, "mostradas": antes["mostradas"] + 1}  # la corrección SÍ mostró la suya

    async def test_creacion_tras_correccion_a_una_sensibilidad_no_relacionable(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b = await h.recuerdo("mi casa"), await h.recuerdo("odio madrugar")
            antes_de_reservar(h, lambda: h.corregir(a, "vivo en la calle Reforma 100"))
            with pytest.raises(LinkEndpointUnavailableError) as error:
                await h.enlaces.propose("s1", a, b)
            assert str(error.value) == ENDPOINT_UNAVAILABLE_MESSAGE  # igual que inexistente
            assert await h.contar("SELECT COUNT(*) AS n FROM memory_links") == 0
            assert await h.contar("SELECT COUNT(*) AS n FROM proposal_reservations"
                                  " WHERE session_id = 's1'") == 0

    async def test_reconfirmacion_tras_olvido(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b = await h.recuerdo("Leo cumple el 15"), await h.recuerdo("regalo para Leo")
            lid = await h.enlazar(a, b)
            await h.corregir(a, "Leo cumple el 16")
            antes = await h.residuos("s1")
            antes_de_reservar(h, lambda: h.memorias.forget_by_id(a))
            with pytest.raises(LinkNotFoundError):
                await h.enlaces.propose_reconfirmation("s1", lid)
            assert await h.residuos("s1") == antes
            assert await h.contar("SELECT COUNT(*) AS n FROM memory_links") == 0
            assert (await h.enlaces.confirm("s1")).kind == "no_proposal"

    async def test_reconfirmacion_tras_otra_correccion(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b = await h.recuerdo("Leo cumple el 15"), await h.recuerdo("regalo para Leo")
            lid = await h.enlazar(a, b)
            await h.corregir(a, "Leo cumple el 16", session="sc1")
            antes_de_reservar(h, lambda: h.corregir(a, "Leo cumple el 17", session="sc2"))
            with pytest.raises(MemoryConflictError):
                await h.enlaces.propose_reconfirmation("s1", lid)
            assert await h.contar("SELECT COUNT(*) AS n FROM memory_links WHERE status = 'proposed'") == 0
            assert await h.contar("SELECT COUNT(*) AS n FROM proposal_reservations"
                                  " WHERE session_id = 's1'") == 0


    @pytest.mark.parametrize("colectivo", ["categoria", "periodo"])
    async def test_reconfirmacion_tras_olvido_colectivo(self, tmp_path: Path, colectivo: str) -> None:
        async with Arnes(tmp_path) as h:
            a = await h.recuerdo("mi vecina Rosa es amable", MemoryClass.PERSON)
            b = await h.recuerdo("odio madrugar")
            lid = await h.enlazar(a, b)
            antes = await h.residuos("s1")
            if colectivo == "categoria":
                accion = lambda: h.memorias.forget_category(CategoryGeneral.PERSONAS)  # noqa: E731
            else:
                accion = lambda: h.memorias.forget_period(  # noqa: E731
                    NOW - timedelta(days=1), NOW + timedelta(days=1))
            antes_de_reservar(h, accion)
            with pytest.raises(LinkNotFoundError):
                await h.enlaces.propose_reconfirmation("s1", lid)
            assert await h.residuos("s1") == antes
            assert await h.contar("SELECT COUNT(*) AS n FROM memory_links") == 0
            assert (await h.enlaces.confirm("s1")).kind == "no_proposal"

    async def test_reconfirmacion_tras_correccion_a_una_sensibilidad_no_relacionable(
        self, tmp_path: Path
    ) -> None:
        async with Arnes(tmp_path) as h:
            a, b = await h.recuerdo("mi casa"), await h.recuerdo("odio madrugar")
            lid = await h.enlazar(a, b)
            antes_de_reservar(h, lambda: h.corregir(a, "vivo en la calle Reforma 100"))
            with pytest.raises(LinkEndpointUnavailableError) as error:
                await h.enlaces.propose_reconfirmation("s1", lid)
            assert str(error.value) == ENDPOINT_UNAVAILABLE_MESSAGE  # igual que inexistente
            assert await h.contar("SELECT COUNT(*) AS n FROM memory_links WHERE status = 'proposed'") == 0
            assert await h.contar("SELECT COUNT(*) AS n FROM proposal_reservations"
                                  " WHERE session_id = 's1'") == 0
            assert (await h.enlaces.confirm("s1")).kind == "no_proposal"

    async def test_reconfirmacion_tras_otra_reconfirmacion_del_mismo_enlace(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b = await h.recuerdo("Leo cumple el 15"), await h.recuerdo("regalo para Leo")
            lid = await h.enlazar(a, b)
            await h.corregir(a, "Leo cumple el 16")
            # Otra instancia del servicio (otra sesión) reconfirma el MISMO
            # enlace entre la lectura y la inserción: el objetivo cambia de versión.
            otro = MemoryLinkService(
                MemoryLinksRepo(h.db), MemoriesRepo(h.db), ProposalReservationsRepo(h.db),
                FieldCrypto(KEY), KeyedDigest(KEY), owner_id="max", clock=h.clock,
                max_proposals_per_hour=100)

            async def reconfirmar_en_otra_sesion() -> None:
                await otro.propose_reconfirmation("s2", lid)
                assert (await otro.confirm("s2")).kind == "reconfirmed"

            antes_de_reservar(h, reconfirmar_en_otra_sesion)
            with pytest.raises(MemoryConflictError):
                await h.enlaces.propose_reconfirmation("s1", lid)
            assert await h.contar("SELECT COUNT(*) AS n FROM memory_links WHERE status = 'proposed'") == 0
            assert await h.contar("SELECT COUNT(*) AS n FROM proposal_reservations"
                                  " WHERE session_id = 's1'") == 0
            assert (await h.enlaces.show(lid)).vigente is True  # la otra quedó intacta
            assert (await h.enlaces.confirm("s1")).kind == "no_proposal"

    async def test_reconfirmacion_con_objetivo_alterado_antes_de_insertar(self, tmp_path: Path) -> None:
        # Alteración simulada del almacenamiento, no una vía accesible al usuario.
        async with Arnes(tmp_path) as h:
            a, b = await h.recuerdo("Leo cumple el 15"), await h.recuerdo("regalo para Leo")
            lid = await h.enlazar(a, b)
            await h.corregir(a, "Leo cumple el 16")
            antes = await h.residuos("s1")
            antes_de_reservar(h, lambda: h.db.execute(
                "UPDATE memory_links SET payload_ciphertext = x'0102' WHERE id = ?", (lid,)))
            with pytest.raises(LinkIntegrityError):
                await h.enlaces.propose_reconfirmation("s1", lid)
            assert await h.residuos("s1") == antes
            fila = await h.db.fetch_one("SELECT payload_ciphertext FROM memory_links WHERE id = ?", (lid,))
            assert bytes(fila["payload_ciphertext"]) == b"\x01\x02"  # ni resellado ni reparado

    async def test_creacion_con_sobre_alterado_sin_cambio_de_version(self, tmp_path: Path) -> None:
        # Alteración simulada del almacenamiento, no una vía accesible al usuario.
        async with Arnes(tmp_path) as h:
            a, b = await h.recuerdo("me gusta el jazz"), await h.recuerdo("odio madrugar")
            antes = await h.residuos("s1")
            antes_de_reservar(h, lambda: h.db.execute(
                "UPDATE memories SET content_ciphertext = x'00' WHERE id = ?", (a,)))
            with pytest.raises(MemoryConflictError):
                await h.enlaces.propose("s1", a, b)
            assert await h.residuos("s1") == antes
            assert (await h.enlaces.confirm("s1")).kind == "no_proposal"

# ---------------------------------------------------------------------------
# 2 · Confirmación realizada y estado posterior distinto
# ---------------------------------------------------------------------------


class TestConfirmacionYEstadoPosterior:
    async def test_activacion_realizada_y_olvido_inmediato(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b = await h.recuerdo("me gusta el jazz"), await h.recuerdo("odio madrugar")
            out = await h.enlaces.propose("s1", a, b)
            despues_de(h, "activate", lambda: h.memorias.forget_by_id(a))
            r = await h.enlaces.confirm("s1")
            assert r.kind == "activated"                      # la operación SÍ se hizo
            assert r.evidence.action_kind is MemoryActionKind.LINK_SAVED
            assert r.evidence.action_id == out.link_id
            assert r.link_id == out.link_id
            assert r.view is None and r.estado_posterior == "retirado"
            assert await h.contar("SELECT COUNT(*) AS n FROM memory_links") == 0

    async def test_reconfirmacion_realizada_y_olvido_inmediato(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b = await h.recuerdo("Leo cumple el 15"), await h.recuerdo("regalo para Leo")
            lid = await h.enlazar(a, b)
            await h.corregir(a, "Leo cumple el 16")
            await h.enlaces.propose_reconfirmation("s1", lid)
            despues_de(h, "reseal_active", lambda: h.memorias.forget_by_id(b))
            r = await h.enlaces.confirm("s1")
            assert r.kind == "reconfirmed"
            assert r.evidence.action_kind is MemoryActionKind.LINK_SAVED and r.evidence.action_id == lid
            assert r.link_id == lid and r.view is None and r.estado_posterior == "retirado"

    async def test_estado_posterior_vigente_o_desactualizado(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b, c = [await h.recuerdo(t) for t in ("me gusta el jazz", "regalo para Leo", "Leo cumple el 15")]
            out = await h.enlaces.propose("s1", a, b)
            r = await h.enlaces.confirm("s1")
            assert r.kind == "activated" and r.link_id == out.link_id
            assert r.estado_posterior == "vigente" and r.view.vigente is True
            out = await h.enlaces.propose("s2", b, c)
            despues_de(h, "activate", lambda: h.corregir(c, "Leo cumple el 16"))
            r = await h.enlaces.confirm("s2")
            assert r.kind == "activated" and r.link_id == out.link_id
            assert r.evidence is not None and r.evidence.action_id == out.link_id
            assert r.estado_posterior == "desactualizado" and r.view.motivo == "extremo_cambiado"

    async def test_cli_no_falla_si_el_enlace_ya_se_retiro(self, tmp_path: Path, capsys, monkeypatch) -> None:
        settings = AsunaSettings(**{  # type: ignore[arg-type]
            "_env_file": None, "master_key": KEY_TXT,
            "paths": {"data_dir": tmp_path / "data", "persona_dir": tmp_path},
            "memory_functional": {"max_proposals_per_hour": 100},
        })
        db = Database(settings.paths.db_file)
        await apply_migrations(db)
        h = SimpleNamespace(db=db)
        svc = MemoryService(MemoriesRepo(db), MemoryExclusionsRepo(db), ProposalReservationsRepo(db),
                            FieldCrypto(KEY), KeyedDigest(KEY), owner_id="max", clock=lambda: NOW,
                            max_proposals_per_hour=100)
        ids = []
        for i, c in enumerate(("me gusta el jazz", "odio madrugar")):
            await svc.propose(f"seed{i}", MemoryCandidate(content=c, memory_class=MemoryClass.PREFERENCE,
                                                          provenance_kind=ProvenanceKind.EXPLICIT_REQUEST))
            ids.append((await svc.confirm(f"seed{i}")).view.id)
        await db.close()
        a, b = ids
        args = lambda **k: SimpleNamespace(memories_command="links", si=False, limit=20, **k)  # noqa: E731
        assert await run_memories(settings, args(links_command="propose", a=a, b=b)) == 0
        capsys.readouterr()
        original = MemoryLinksRepo.activate

        async def compuerta(self, *a_, **k_):  # noqa: ANN001, ANN202
            resultado = await original(self, *a_, **k_)
            otro = MemoryService(MemoriesRepo(self.db), MemoryExclusionsRepo(self.db),
                                 ProposalReservationsRepo(self.db), FieldCrypto(KEY), KeyedDigest(KEY),
                                 owner_id="max")
            await otro.forget_by_id(a)
            return resultado

        monkeypatch.setattr(MemoryLinksRepo, "activate", compuerta)
        assert await run_memories(settings, args(links_command="confirm")) == 0
        out = capsys.readouterr().out
        assert "Listo, los relacioné" in out and "retir" in out
        assert h is not None


# ---------------------------------------------------------------------------
# 3 · El enlace objetivo se autentica y esa comprobación se liga a la escritura
# ---------------------------------------------------------------------------


class TestObjetivoAutenticado:
    async def _reconfirmacion_pendiente(self, h: Arnes) -> tuple[str, str]:
        a, b = await h.recuerdo("Leo cumple el 15"), await h.recuerdo("regalo para Leo")
        lid = await h.enlazar(a, b)
        await h.corregir(a, "Leo cumple el 16")
        out = await h.enlaces.propose_reconfirmation("s1", lid)
        return lid, out.link_id

    async def test_objetivo_discordante_no_se_resella(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            lid, pid = await self._reconfirmacion_pendiente(h)
            version = await h.contar("SELECT row_version AS n FROM memory_links WHERE id = ?", lid)
            await h.db.execute("UPDATE memory_links SET payload_ciphertext = x'00ff' WHERE id = ?", (lid,))
            assert (await h.enlaces.list()).views[0].motivo == "carga_discordante"
            r = await h.enlaces.confirm("s1")
            assert r.kind == "target_discordant"
            assert r.evidence is None and r.view is None
            fila = await h.db.fetch_one("SELECT payload_ciphertext, row_version FROM memory_links WHERE id = ?", (lid,))
            assert fila["payload_ciphertext"] == b"\x00\xff" and fila["row_version"] == version  # ni resellado ni reparado
            prop = await h.db.fetch_one("SELECT status FROM memory_links WHERE id = ?", (pid,))
            assert prop["status"] == "proposed"  # la propuesta no se consume como confirmada
            assert await ProposalReservationsRepo(h.db).active_domain("max", "s1", NOW) == "memory"
            assert (await h.enlaces.list()).views[0].vigente is False
            # La vía explícita de rechazo sigue.
            assert await h.enlaces.reject("s1") is True
            assert await ProposalReservationsRepo(h.db).active_domain("max", "s1", NOW) is None

    async def test_la_carga_validada_del_objetivo_se_liga_a_la_escritura(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            lid, _pid = await self._reconfirmacion_pendiente(h)

            async def alterar() -> None:
                await h.db.execute("UPDATE memory_links SET payload_ciphertext = x'0102' WHERE id = ?", (lid,))

            antes_de(h, "reseal_active", alterar)  # el servicio ya validó la carga buena
            r = await h.enlaces.confirm("s1")
            assert r.kind == "target_discordant" and r.evidence is None
            fila = await h.db.fetch_one("SELECT payload_ciphertext FROM memory_links WHERE id = ?", (lid,))
            assert fila["payload_ciphertext"] == b"\x01\x02"

    async def test_la_carga_validada_de_la_propuesta_se_liga_a_la_activacion(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b = await h.recuerdo("uno"), await h.recuerdo("dos")
            out = await h.enlaces.propose("s1", a, b)

            async def alterar() -> None:
                await h.db.execute("UPDATE memory_links SET payload_ciphertext = x'0102' WHERE id = ?",
                                   (out.link_id,))

            antes_de(h, "activate", alterar)  # el servicio ya validó la carga de la propuesta
            r = await h.enlaces.confirm("s1")
            assert r.kind == "discordant" and r.evidence is None
            fila = await h.db.fetch_one("SELECT status FROM memory_links WHERE id = ?", (out.link_id,))
            assert fila["status"] == "proposed"


# ---------------------------------------------------------------------------
# Controles: pasan en el padre y con el correctivo
# ---------------------------------------------------------------------------


class TestControles:
    async def test_si_la_propuesta_gana_el_olvido_la_retira(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b = await h.recuerdo("me gusta el jazz"), await h.recuerdo("odio madrugar")
            await h.enlaces.propose("s1", a, b)
            await h.memorias.forget_by_id(a)
            assert await h.contar("SELECT COUNT(*) AS n FROM memory_links") == 0
            assert await ProposalReservationsRepo(h.db).active_domain("max", "s1", NOW) is None
            assert (await h.enlaces.confirm("s1")).kind == "no_proposal"

    async def test_si_la_reconfirmacion_gana_el_olvido_la_retira(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b = await h.recuerdo("Leo cumple el 15"), await h.recuerdo("regalo para Leo")
            lid = await h.enlazar(a, b)
            await h.corregir(a, "Leo cumple el 16")
            await h.enlaces.propose_reconfirmation("s1", lid)
            await h.memorias.forget_by_id(b)
            assert await h.contar("SELECT COUNT(*) AS n FROM memory_links") == 0
            assert await ProposalReservationsRepo(h.db).active_domain("max", "s1", NOW) is None

    async def test_creacion_y_reconfirmacion_normales(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b = await h.recuerdo("Leo cumple el 15"), await h.recuerdo("regalo para Leo")
            out = await h.enlaces.propose("s1", a, b)
            assert any("Leo cumple el 15" in l for l in out.preview_lines)
            r = await h.enlaces.confirm("s1")
            assert r.kind == "activated" and r.view.vigente is True
            await h.corregir(a, "Leo cumple el 16")
            await h.enlaces.propose_reconfirmation("s2", out.link_id)
            r = await h.enlaces.confirm("s2")
            assert r.kind == "reconfirmed" and r.view.vigente is True

    async def test_correccion_inmediata_tras_activar_deja_la_vista_desactualizada(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b = await h.recuerdo("Leo cumple el 15"), await h.recuerdo("regalo para Leo")
            await h.enlaces.propose("s1", a, b)
            despues_de(h, "activate", lambda: h.corregir(a, "Leo cumple el 16"))
            r = await h.enlaces.confirm("s1")
            assert r.kind == "activated" and r.evidence is not None
            assert r.view is not None and r.view.vigente is False and r.view.motivo == "extremo_cambiado"

    async def test_indice_del_objetivo_alterado_no_se_reconfirma(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b, c = [await h.recuerdo(t) for t in ("Leo cumple el 15", "regalo para Leo", "otro")]
            lid = await h.enlazar(a, b)
            await h.corregir(a, "Leo cumple el 16")
            await h.enlaces.propose_reconfirmation("s1", lid)
            low, high = h.enlaces.pair_of(a, c)
            await h.db.execute("UPDATE memory_links SET endpoint_low = ?, endpoint_high = ? WHERE id = ?",
                               (low, high, lid))
            antes = await h.db.fetch_one("SELECT payload_ciphertext, row_version FROM memory_links WHERE id = ?", (lid,))
            r = await h.enlaces.confirm("s1")
            assert r.kind != "reconfirmed" and r.evidence is None
            ahora = await h.db.fetch_one("SELECT payload_ciphertext, row_version FROM memory_links WHERE id = ?", (lid,))
            assert (ahora["payload_ciphertext"], ahora["row_version"]) == (antes["payload_ciphertext"], antes["row_version"])

    async def test_rechazo_y_expiracion_de_una_reconfirmacion(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b = await h.recuerdo("Leo cumple el 15"), await h.recuerdo("regalo para Leo")
            lid = await h.enlazar(a, b)
            await h.corregir(a, "Leo cumple el 16")
            await h.enlaces.propose_reconfirmation("s1", lid)
            assert await h.enlaces.reject("s1") is True
            await h.enlaces.propose_reconfirmation("s2", lid)
            h.clock.m = NOW + timedelta(minutes=11)
            assert (await h.enlaces.confirm("s2")).kind == "expired"
            assert await h.contar("SELECT COUNT(*) AS n FROM memory_links WHERE status = 'proposed'") == 0
