"""M2-D3 · intercalaciones con DOS conexiones reales.

`Database` distintas sobre el mismo archivo, `asyncio.gather`: dos escritores
de verdad, no dos corrutinas sobre la misma conexión. Se comprueba que una
operación perdedora nunca borra el resultado ganador y que la recuperación,
que no escribe, tampoco se declara inmune: revalida la referencia y las
prioridades antes de responder.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from pathlib import Path

from test_memoria_m2c_aceptacion import DIGEST, Arnes, tras

from asuna.core.memory.capability import MemoryCapability
from asuna.core.memory.links import MemoryLinkService
from asuna.core.memory.models import (
    MemoryClass,
    PendingProposalExistsError,
    ProvenanceKind,
)
from asuna.core.memory.service import MemoryCandidate, MemoryService
from asuna.storage.db import Database
from asuna.storage.repos.memories import MemoriesRepo
from asuna.storage.repos.memory_exclusions import MemoryExclusionsRepo
from asuna.storage.repos.memory_links import MemoryLinksRepo
from asuna.storage.repos.memory_selections import MemorySelectionsRepo
from asuna.storage.repos.proposal_reservations import ProposalReservationsRepo

TTL = timedelta(minutes=10)


def enlaces(db: Database, h: Arnes) -> MemoryLinkService:
    return MemoryLinkService(
        MemoryLinksRepo(db), MemoriesRepo(db), ProposalReservationsRepo(db), h.crypto,
        DIGEST, owner_id="max", clock=h.clock, max_proposals_per_hour=100)


def memorias(db: Database, h: Arnes) -> MemoryService:
    return MemoryService(
        MemoriesRepo(db), MemoryExclusionsRepo(db), ProposalReservationsRepo(db), h.crypto,
        DIGEST, owner_id="max", selections=MemorySelectionsRepo(db), clock=h.clock,
        max_proposals_per_hour=100)


async def ledger(h: Arnes, sesion: str = "s1") -> tuple | None:
    fila = await h.db.fetch_one(
        "SELECT action_kind, action_id, link_operation, link_version"
        " FROM memory_confirm_ledger WHERE session_id = ?", (sesion,))
    return None if fila is None else tuple(fila)


class TestDosConexiones:
    async def _dos(self, tmp_path: Path, h: Arnes) -> tuple[Database, Database]:
        return Database(tmp_path / "asuna.db"), Database(tmp_path / "asuna.db")

    async def test_dos_confirmaciones_una_sola_operacion_y_un_solo_registro(
        self, tmp_path: Path
    ) -> None:
        async with Arnes(tmp_path) as h:
            a = await h.recuerdo("me gusta estudiar por las mananas")
            b = await h.recuerdo("mi horario de trabajo es de nueve a seis")
            await h.enlaces.propose("s1", a, b)
            db_a, db_b = await self._dos(tmp_path, h)
            try:
                sa, sb = enlaces(db_a, h), enlaces(db_b, h)
                r1, r2 = await asyncio.gather(sa.confirm("s1"), sb.confirm("s1"))
                activaron = [r for r in (r1, r2) if r.evidence is not None]
                assert len(activaron) == 1
                perdedor = r2 if activaron[0] is r1 else r1
                assert perdedor.evidence is None
                # Un solo enlace activo y UN registro, el del ganador.
                filas = await h.db.fetch_all(
                    "SELECT id FROM memory_links WHERE status = 'active'")
                assert len(filas) == 1
                registro = await ledger(h)
                assert registro[:3] == ("link_saved", activaron[0].link_id, "created")
            finally:
                await db_a.close()
                await db_b.close()

    async def test_confirmar_contra_crear_otra_interaccion(self, tmp_path: Path) -> None:
        """Gane quien gane: si la propuesta nueva se creó, la ventana anterior
        está cerrada; si no se creó, no la borró."""
        async with Arnes(tmp_path) as h:
            a = await h.recuerdo("me gusta estudiar por las mananas")
            b = await h.recuerdo("mi horario de trabajo es de nueve a seis")
            await h.enlaces.propose("s1", a, b)
            db_a, db_b = await self._dos(tmp_path, h)
            try:
                sa, mb = enlaces(db_a, h), memorias(db_b, h)

                async def crear() -> str:
                    try:
                        await mb.propose("s1", MemoryCandidate(
                            content="me gusta el cafe de olla",
                            memory_class=MemoryClass.PREFERENCE,
                            provenance_kind=ProvenanceKind.EXPLICIT_REQUEST))
                        return "creada"
                    except PendingProposalExistsError:
                        return "ocupada"   # el ÚNICO fallo esperable aquí

                confirmacion, creacion = await asyncio.gather(sa.confirm("s1"), crear())
                registro = await ledger(h)
                if creacion == "creada":
                    # La creación cerró la ventana; nada la reabre.
                    assert registro is None
                else:
                    # No se creó nada: si la confirmación ocurrió, su registro
                    # sigue intacto.
                    if confirmacion.evidence is not None:
                        assert registro is not None
                        assert registro[1] == confirmacion.link_id
            finally:
                await db_a.close()
                await db_b.close()

    async def test_confirmar_contra_olvidar_no_deja_registro_huerfano(
        self, tmp_path: Path
    ) -> None:
        """Si el olvido gana, el enlace y su registro caen juntos; si gana la
        confirmación, el olvido posterior se lleva los dos. En ningún orden
        queda un registro apuntando a un enlace inexistente."""
        async with Arnes(tmp_path) as h:
            a = await h.recuerdo("me gusta estudiar por las mananas")
            b = await h.recuerdo("mi horario de trabajo es de nueve a seis")
            await h.enlaces.propose("s1", a, b)
            db_a, db_b = await self._dos(tmp_path, h)
            try:
                sa, mb = enlaces(db_a, h), memorias(db_b, h)
                await asyncio.gather(
                    sa.confirm("s1"), mb.forget_by_id(b, session_id="otra"))
                registro = await ledger(h)
                activos = [f[0] for f in await h.db.fetch_all(
                    "SELECT id FROM memory_links WHERE status = 'active'")]
                assert activos == []          # el olvido se llevó el enlace
                assert registro is None       # y su registro
            finally:
                await db_a.close()
                await db_b.close()

    async def test_la_separacion_por_tipos_es_propia(self, tmp_path: Path) -> None:
        """Sin carrera: la ruta de RECUERDOS nunca ve una fila de enlace. Este
        resultado no depende de ninguna concurrencia, y por eso vive aparte de
        la prueba de carrera."""
        async with Arnes(tmp_path) as h:
            a = await h.recuerdo("me gusta estudiar por las mananas")
            b = await h.recuerdo("mi horario de trabajo es de nueve a seis")
            await h.enlaces.propose("s1", a, b)
            assert (await h.enlaces.confirm("s1")).evidence is not None
            assert await memorias(h.db, h).recover_confirmation("s1") is None
            assert await memorias(h.db, h).confirm_reference("s1") is None

    async def test_recuperar_contra_crear_con_dos_conexiones(self, tmp_path: Path) -> None:
        """La carrera de verdad, con la clase de operación correcta.

        Primero se demuestra que SIN escritor concurrente la recuperación
        devuelve la evidencia esperada; después, la misma recuperación con una
        compuerta que fuerza el orden —la creación termina justo después de
        leer el estado del enlace, en OTRA conexión— no devuelve nada y no
        activa la propuesta nueva."""
        async with Arnes(tmp_path) as h:
            a = await h.recuerdo("me gusta estudiar por las mananas")
            b = await h.recuerdo("mi horario de trabajo es de nueve a seis")
            await h.enlaces.propose("s1", a, b)
            confirmada = await h.enlaces.confirm("s1")
            assert confirmada.evidence is not None

            # (1) Sin escritor concurrente: la recuperación sí funciona.
            base = MemoryCapability(h.memorias, "max", links=h.enlaces)
            previa = await base.handle_link_confirmation_replay("s1")
            assert previa is not None
            assert previa.historical_evidence == (confirmada.evidence,)

            db_a, db_b = await self._dos(tmp_path, h)
            try:
                enlaces_a = enlaces(db_a, h)
                cap = MemoryCapability(memorias(db_a, h), "max", links=enlaces_a)
                mb = memorias(db_b, h)
                hecho = {"veces": 0}

                async def crear() -> None:
                    if hecho["veces"]:
                        return
                    hecho["veces"] += 1
                    await mb.propose("s1", MemoryCandidate(
                        content="me gusta el cafe de olla",
                        memory_class=MemoryClass.PREFERENCE,
                        provenance_kind=ProvenanceKind.EXPLICIT_REQUEST))

                tras(enlaces_a, "link_state", crear)
                recuperado = await cap.handle_link_confirmation_replay("s1")

                assert hecho["veces"] == 1          # la compuerta corrió
                assert recuperado is None           # invalidada: no se devuelve
                # La propuesta nueva sigue pendiente, sin activar.
                assert int((await h.db.fetch_one(
                    "SELECT COUNT(*) FROM memories WHERE status = 'proposed'"))[0]) == 1
                assert await ledger(h) is None      # la creación cerró la ventana
            finally:
                await db_a.close()
                await db_b.close()
