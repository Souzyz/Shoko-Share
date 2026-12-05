"""M2-D2 d · servicio de enlaces: crear, leer, elegir, cancelar y consumir la
aclaración; `propose`/`propose_reconfirmation` con consumo en UNA transacción.

Funcionalidad NUEVA (aceptación): nada de esto existe en el padre.

Dos niveles, probados por separado y sin expectativas contradictorias:
- ROLLBACK dentro del servicio: si la transacción que consume la aclaración
  falla (límite, extremo cambiado), la aclaración y su reserva quedan
  EXACTAMENTE como estaban (`TestConsumir.*_deshace_y_conserva`);
- CANCELACIÓN posterior, decidida por quien llama y condicionada a id +
  versión: con el estado leído borra y libera; con uno viejo no toca nada.

Las carreras usan dos conexiones reales (`Database` distintas sobre el mismo
archivo, BEGIN IMMEDIATE), como `test_proposal_coordination.py`.
"""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import timedelta
from pathlib import Path

import pytest

from test_memoria_m2c_aceptacion import BASE, DIGEST, Arnes, Clock

from asuna.core.memory.links import ClarificationState, MemoryLinkService
from asuna.core.memory.models import (
    ClarificationChangedError,
    ClarificationGoneError,
    DuplicateLinkError,
    LinkEndpointUnavailableError,
    MemoryActionKind,
    MemoryCandidate,
    MemoryClass,
    MemoryConflictError,
    PendingProposalExistsError,
    ProposalRateLimitedError,
    ProvenanceKind,
)
from asuna.storage.db import Database, transaction
from asuna.storage.repos.memories import MemoriesRepo
from asuna.storage.repos.memory_links import MemoryLinksRepo
from asuna.storage.repos.proposal_reservations import ProposalReservationsRepo
from asuna.storage.repos.proposal_shown_events import insert_shown_event
from asuna.storage.timefmt import to_utc_iso


def servicio(db: Database, clock: Clock, crypto, *, maximo: int = 100) -> MemoryLinkService:  # noqa: ANN001
    return MemoryLinkService(
        MemoryLinksRepo(db), MemoriesRepo(db), ProposalReservationsRepo(db), crypto, DIGEST,
        owner_id="max", clock=clock, max_proposals_per_hour=maximo)


async def cuatro(h: Arnes) -> tuple[str, str, str, str]:
    return (await h.recuerdo("clases de guitarra los martes"),
            await h.recuerdo("clases de ingles los jueves"),
            await h.recuerdo("mi horario de trabajo es de nueve a seis"),
            await h.recuerdo("horario del gimnasio por la tarde"))


async def estado(h: Arnes, sesion: str = "s1") -> dict:
    fila = await h.db.fetch_one(
        "SELECT id, row_version, payload_ciphertext, expires_at FROM memory_link_clarifications"
        " WHERE session_id = ?", (sesion,))
    reserva = await h.db.fetch_one(
        "SELECT proposal_ref, expires_at, domain FROM proposal_reservations WHERE session_id = ?",
        (sesion,))
    return {
        "aclaracion": None if fila is None else tuple(fila),
        "reserva": None if reserva is None else tuple(reserva),
        "propuestas": [tuple(r) for r in await h.db.fetch_all(
            "SELECT id, session_id FROM memory_links WHERE status = 'proposed'")],
        "activos": (await h.db.fetch_one("SELECT COUNT(*) FROM memory_links WHERE status = 'active'"))[0],
        "mostradas": (await h.db.fetch_one("SELECT COUNT(*) FROM proposal_shown_events"))[0],
    }


async def mostradas(h: Arnes, n: int, sesion: str = "otra") -> None:
    def work(conn: sqlite3.Connection) -> None:
        with transaction(conn):
            for _ in range(n):
                insert_shown_event(conn, "max", sesion, h.clock.m)
    await h.db.run(work)


async def un_lado(h: Arnes, sesion: str = "s1") -> tuple[ClarificationState, tuple]:
    a, b, c, d = await cuatro(h)
    st = await h.enlaces.begin_clarification(sesion, (((a, 1), (b, 1)), ((c, 1),)))
    return st, (a, b, c, d)


# ---------------------------------------------------------------------------
# Crear
# ---------------------------------------------------------------------------


class TestCrear:
    async def test_fila_reserva_y_ledger_en_una_transaccion(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            await h.memorias.propose("s1", MemoryCandidate(
                content="me gusta el cafe de olla", memory_class=MemoryClass.PREFERENCE,
                provenance_kind=ProvenanceKind.EXPLICIT_REQUEST))
            await h.memorias.confirm("s1")
            assert await h.memorias.replay_available("s1")
            antes = (await estado(h))["mostradas"]
            st, (a, b, c, _) = await un_lado(h)
            env = st.envelope
            assert env is not None and env.pendiente == 0
            assert [x.id for x in env.sides[0].candidates] == [a, b] and env.sides[0].shown
            assert env.sides[1].chosen == 0 and not env.sides[1].shown
            e = await estado(h)
            assert e["reserva"] == (st.clarification_id, to_utc_iso(BASE + timedelta(minutes=10)), "memory")
            assert e["aclaracion"][0] == st.clarification_id and e["aclaracion"][1] == 0
            assert e["mostradas"] == antes  # la aclaración no consume un evento
            assert not await h.memorias.replay_available("s1")  # ledger retirado

    async def test_limite_previo_no_deja_nada(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b, c, _ = await cuatro(h)
            await mostradas(h, 2)
            with pytest.raises(ProposalRateLimitedError):
                await servicio(h.db, h.clock, h.crypto, maximo=2).begin_clarification(
                    "s1", (((a, 1), (b, 1)), ((c, 1),)))
            e = await estado(h)
            assert (e["aclaracion"], e["reserva"], e["mostradas"]) == (None, None, 2)

    async def test_candidato_cambiado_o_no_permitido_no_deja_nada(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b, c, _ = await cuatro(h)
            with pytest.raises(MemoryConflictError):
                await h.enlaces.begin_clarification("s1", (((a, 1), (b, 9)), ((c, 1),)))
            await h.db.execute("UPDATE memories SET sensitivity = 'private' WHERE id = ?", (b,))
            with pytest.raises(LinkEndpointUnavailableError):
                await h.enlaces.begin_clarification("s1", (((a, 1), (b, 1)), ((c, 1),)))
            e = await estado(h)
            assert (e["aclaracion"], e["reserva"]) == (None, None)

    async def test_sesion_ocupada_por_otra_cosa(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b, c, d = await cuatro(h)
            await h.enlaces.propose("s1", c, d)
            with pytest.raises(PendingProposalExistsError):
                await h.enlaces.begin_clarification("s1", (((a, 1), (b, 1)), ((c, 1),)))
            # Recordatorio legado (pending_actions con el prefijo de la sesión).
            await h.db.execute(
                "INSERT INTO pending_actions (id, tool_name, params, preview, risk, idempotency_key,"
                " created_at, expires_at, status) VALUES ('p1', 'reminder', 'x', 'x', 'low',"
                " 'reminder:s2:p1', ?, ?, 'pending')",
                (to_utc_iso(BASE), to_utc_iso(BASE + timedelta(minutes=10))))
            with pytest.raises(PendingProposalExistsError):
                await h.enlaces.begin_clarification("s2", (((a, 1), (b, 1)), ((c, 1),)))
            assert (await estado(h, "s2"))["aclaracion"] is None

    async def test_purga_oportunista_al_crear_otra(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b, c, _ = await cuatro(h)
            vieja = await h.enlaces.begin_clarification("vieja", (((a, 1), (b, 1)), ((c, 1),)))
            h.clock.m += timedelta(minutes=11)
            # Sin actividad, la vencida sigue en la tabla: vencer no borra.
            assert (await estado(h, "vieja"))["aclaracion"] is not None
            await h.enlaces.begin_clarification("nueva", (((a, 1), (b, 1)), ((c, 1),)))
            assert (await estado(h, "vieja"))["aclaracion"] is None
            ids = [r[0] for r in await h.db.fetch_all("SELECT proposal_ref FROM proposal_reservations")]
            assert vieja.clarification_id not in ids


# ---------------------------------------------------------------------------
# Leer y mostrar
# ---------------------------------------------------------------------------


class TestLeer:
    async def test_vigente_y_vencida(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            await un_lado(h)
            assert await h.enlaces.has_clarification("s1")
            h.clock.m += timedelta(minutes=10)
            assert not await h.enlaces.has_clarification("s1")
            st = await h.enlaces.clarification_of("s1")
            assert st is not None and not st.vigente and st.envelope is not None

    async def test_carga_no_verificable(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            await un_lado(h)
            await h.db.execute("UPDATE memory_link_clarifications SET session_id = 'otra'")
            assert (await h.enlaces.clarification_of("otra")).envelope is None  # ligado a la sesión

    async def test_etiquetas_en_orden_y_con_la_version_vista(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            st, _ = await un_lado(h)
            assert await h.enlaces.clarification_labels(st, 0) == (
                "clases de guitarra los martes", "clases de ingles los jueves")

    async def test_la_puerta_va_antes_de_descifrar(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            st, (a, b, _, _) = await un_lado(h)
            await h.db.execute("UPDATE memories SET sensitivity = 'private' WHERE id = ?", (b,))
            h.descifrados.reiniciar()
            with pytest.raises(LinkEndpointUnavailableError):
                await h.enlaces.clarification_labels(st, 0)
            assert b not in h.descifrados.recuerdos

    async def test_una_version_distinta_no_se_muestra(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            st, (a, _, _, _) = await un_lado(h)
            await h.corregir(a, "clases de guitarra los miercoles")
            h.descifrados.reiniciar()
            with pytest.raises(MemoryConflictError):
                await h.enlaces.clarification_labels(st, 0)
            assert a not in h.descifrados.recuerdos


# ---------------------------------------------------------------------------
# Elegir
# ---------------------------------------------------------------------------


class TestElegir:
    async def test_el_ultimo_lado_no_se_persiste(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            st, (a, b, c, _) = await un_lado(h)
            antes = await estado(h)
            r = await h.enlaces.choose_in_clarification("s1", st, 2)
            assert r.kind == "complete" and r.consumption is not None
            assert (r.consumption.a, r.consumption.b) == ((b, 1), (c, 1))
            assert r.consumption.required == ((a, 1), (b, 1))
            assert await estado(h) == antes  # nada creado: elegir no confirma

    async def test_dos_lados_se_preguntan_en_orden_sin_renovar(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b, c, d = await cuatro(h)
            st = await h.enlaces.begin_clarification("s1", (((a, 1), (b, 1)), ((c, 1), (d, 1))))
            assert not st.envelope.sides[1].shown  # conservado, aún no mostrado
            h.clock.m += timedelta(minutes=4)
            r = await h.enlaces.choose_in_clarification("s1", st, 1)
            assert r.kind == "advanced" and r.state is not None
            assert r.state.row_version == 1 and r.state.envelope.pendiente == 1
            assert r.state.envelope.sides[1].shown
            e = await estado(h)
            assert e["aclaracion"][1] == 1 and e["aclaracion"][3] == to_utc_iso(BASE + timedelta(minutes=10))
            r2 = await h.enlaces.choose_in_clarification("s1", r.state, 2)
            assert r2.kind == "complete" and (r2.consumption.a, r2.consumption.b) == ((a, 1), (d, 1))

    async def test_un_estado_viejo_no_elige(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b, c, d = await cuatro(h)
            st = await h.enlaces.begin_clarification("s1", (((a, 1), (b, 1)), ((c, 1), (d, 1))))
            assert (await h.enlaces.choose_in_clarification("s1", st, 1)).kind == "advanced"
            antes = await estado(h)
            assert (await h.enlaces.choose_in_clarification("s1", st, 2)).kind == "changed"
            assert await estado(h) == antes

    async def test_cambia_un_candidato_no_elegido(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b, c, d = await cuatro(h)
            st = await h.enlaces.begin_clarification("s1", (((a, 1), (b, 1)), ((c, 1), (d, 1))))
            await h.corregir(b, "clases de ingles los viernes")
            antes = await estado(h)
            assert (await h.enlaces.choose_in_clarification("s1", st, 1)).kind == "candidate_changed"
            assert await estado(h) == antes

    async def test_completar_con_un_candidato_no_elegido_cambiado(self, tmp_path: Path) -> None:
        """El espejo del anterior en la rama que COMPLETA (correctivo de la
        revisión adversarial): completar no persiste nada, pero tampoco se
        acepta sobre una lista distinta de la que el usuario vio. Antes devolvía el
        consumo y las salidas que no consumen contestaban sobre ella."""
        async with Arnes(tmp_path) as h:
            st, (_, b, _, _) = await un_lado(h)
            await h.corregir(b, "clases de ingles los viernes")
            antes = await estado(h)
            r = await h.enlaces.choose_in_clarification("s1", st, 1)
            assert r.kind == "candidate_changed" and r.consumption is None
            assert await estado(h) == antes

    async def test_completar_con_un_candidato_no_disponible(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            st, (_, b, _, _) = await un_lado(h)
            await h.memorias.forget_by_id(b, session_id="otra")
            antes = await estado(h)
            r = await h.enlaces.choose_in_clarification("s1", st, 1)
            assert r.kind == "candidate_unavailable" and r.consumption is None
            assert await estado(h) == antes

    async def test_completar_sobre_una_aclaracion_que_ya_no_esta(self, tmp_path: Path) -> None:
        """La misma precondición de id + versión que exige la rama que avanza:
        la detecta al elegir, no más tarde al proponer."""
        async with Arnes(tmp_path) as h:
            st, _ = await un_lado(h)
            assert await h.enlaces.cancel_clarification("s1", st)
            r = await h.enlaces.choose_in_clarification("s1", st, 1)
            assert r.kind == "gone" and r.consumption is None


# ---------------------------------------------------------------------------
# Consumir: la propuesta de siempre, en UNA transacción
# ---------------------------------------------------------------------------


class TestConsumir:
    async def test_ok_propone_con_lo_que_max_vio_y_re_liga_extendiendo(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            st, (a, b, c, _) = await un_lado(h)
            h.clock.m += timedelta(minutes=8)
            r = await h.enlaces.choose_in_clarification("s1", st, 1)
            out = await h.enlaces.propose("s1", a, c, consuming=r.consumption)
            e = await estado(h)
            assert e["aclaracion"] is None
            assert e["propuestas"] == [(out.link_id, "s1")]
            # La reserva es ahora la de la propuesta y vence con ella (BASE+18).
            assert e["reserva"] == (out.link_id, to_utc_iso(BASE + timedelta(minutes=18)), "memory")
            assert e["mostradas"] == 1 and out.contents
            confirmado = await h.enlaces.confirm("s1")
            assert confirmado.evidence.action_kind is MemoryActionKind.LINK_SAVED

    async def test_limite_al_consumir_deshace_y_conserva(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            st, (a, b, c, _) = await un_lado(h)
            r = await h.enlaces.choose_in_clarification("s1", st, 1)
            await mostradas(h, 2)  # otra sesión agotó el cupo entre listar y elegir
            antes = await estado(h)
            with pytest.raises(ProposalRateLimitedError):
                await servicio(h.db, h.clock, h.crypto, maximo=2).propose(
                    "s1", a, c, consuming=r.consumption)
            assert await estado(h) == antes  # rollback: aclaración y reserva intactas
            # Nivel 2: la cancelación la decide quien llama, con el estado leído.
            assert await h.enlaces.cancel_clarification("s1", st)
            assert (await estado(h))["reserva"] is None

    async def test_extremo_cambiado_no_toca_nada(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            st, (a, b, c, _) = await un_lado(h)
            r = await h.enlaces.choose_in_clarification("s1", st, 1)
            await h.corregir(c, "mi horario de trabajo es de diez a siete")
            antes = await estado(h)
            with pytest.raises(MemoryConflictError):
                await h.enlaces.propose("s1", a, c, consuming=r.consumption)
            assert await estado(h) == antes

    async def test_la_lista_del_ultimo_lado_debe_seguir_vigente(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            st, (a, b, c, _) = await un_lado(h)
            r = await h.enlaces.choose_in_clarification("s1", st, 1)  # elige a
            await h.corregir(b, "clases de ingles los viernes")  # el NO elegido
            antes = await estado(h)
            with pytest.raises(MemoryConflictError):
                await h.enlaces.propose("s1", a, c, consuming=r.consumption)
            assert await estado(h) == antes

    async def test_otro_turno_ya_eligio(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b, c, d = await cuatro(h)
            st = await h.enlaces.begin_clarification("s1", (((a, 1), (b, 1)), ((c, 1), (d, 1))))
            viejo = await h.enlaces.choose_in_clarification("s1", st, 1)
            nuevo = await h.enlaces.choose_in_clarification("s1", viejo.state, 1)
            antes = await estado(h)
            # Un consumo con una identidad que ya no es la vigente no toca nada.
            falso = nuevo.consumption.__class__(
                state=st, a=nuevo.consumption.a, b=nuevo.consumption.b,
                required=nuevo.consumption.required)
            with pytest.raises(ClarificationChangedError):
                await h.enlaces.propose("s1", a, c, consuming=falso)
            assert await estado(h) == antes

    async def test_vencida_no_se_consume(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            st, (a, b, c, _) = await un_lado(h)
            r = await h.enlaces.choose_in_clarification("s1", st, 1)
            h.clock.m += timedelta(minutes=10)
            with pytest.raises(ClarificationGoneError):
                await h.enlaces.propose("s1", a, c, consuming=r.consumption)
            assert (await estado(h))["propuestas"] == []

    async def test_reconfirmacion_consumiendo(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            st, (a, b, c, _) = await un_lado(h)
            enlace = await h.enlazar_por_servicio(a, c, session="sl")
            await h.corregir(c, "mi horario de trabajo es de diez a siete")
            st = await h.enlaces.clarification_of("s1")
            # El lado fijo cambió de versión: consumir exige la versión vista.
            r = await h.enlaces.choose_in_clarification("s1", st, 1)
            with pytest.raises(MemoryConflictError):
                await h.enlaces.propose_reconfirmation("s1", enlace, consuming=r.consumption)
            assert await h.enlaces.cancel_clarification("s1", st)
            c2 = await h.version(c)
            st2 = await h.enlaces.begin_clarification("s1", (((a, 1), (b, 1)), ((c, c2),)))
            r2 = await h.enlaces.choose_in_clarification("s1", st2, 1)
            with pytest.raises(DuplicateLinkError):
                await h.enlaces.propose("s1", a, c, consuming=r2.consumption)
            out = await h.enlaces.propose_reconfirmation("s1", enlace, consuming=r2.consumption)
            e = await estado(h)
            assert out.reconfirms == enlace and e["aclaracion"] is None
            assert e["reserva"][0] == out.link_id


class TestCancelar:
    async def test_solo_con_el_estado_leido(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b, c, d = await cuatro(h)
            st = await h.enlaces.begin_clarification("s1", (((a, 1), (b, 1)), ((c, 1), (d, 1))))
            nuevo = (await h.enlaces.choose_in_clarification("s1", st, 1)).state
            assert not await h.enlaces.cancel_clarification("s1", st)  # perdió la carrera
            assert (await estado(h))["aclaracion"] is not None
            assert await h.enlaces.cancel_clarification("s1", nuevo)
            e = await estado(h)
            assert (e["aclaracion"], e["reserva"]) == (None, None)


# ---------------------------------------------------------------------------
# Carreras con dos conexiones reales
# ---------------------------------------------------------------------------


class TestDosConexiones:
    async def _dos(self, tmp_path: Path, h: Arnes) -> tuple[Database, Database, MemoryLinkService, MemoryLinkService]:
        db_a, db_b = Database(tmp_path / "asuna.db"), Database(tmp_path / "asuna.db")
        return db_a, db_b, servicio(db_a, h.clock, h.crypto), servicio(db_b, h.clock, h.crypto)

    async def test_consumir_contra_cancelar(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            st, (a, b, c, _) = await un_lado(h)
            r = await h.enlaces.choose_in_clarification("s1", st, 1)
            db_a, db_b, sa, sb = await self._dos(tmp_path, h)
            try:
                async def consumir() -> str:
                    try:
                        await sa.propose("s1", a, c, consuming=r.consumption)
                        return "propuesta"
                    except (ClarificationGoneError, ClarificationChangedError):
                        return "perdio"

                res = await asyncio.gather(consumir(), sb.cancel_clarification("s1", st))
                e = await estado(h)
                if res[0] == "propuesta":
                    assert res[1] is False
                    assert e["aclaracion"] is None and len(e["propuestas"]) == 1
                    assert e["reserva"][0] == e["propuestas"][0][0]
                else:
                    assert res[1] is True
                    assert (e["aclaracion"], e["reserva"], e["propuestas"]) == (None, None, [])
            finally:
                await db_a.close()
                await db_b.close()

    async def test_dos_consumos_una_propuesta(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            st, (a, b, c, _) = await un_lado(h)
            r1 = await h.enlaces.choose_in_clarification("s1", st, 1)
            r2 = await h.enlaces.choose_in_clarification("s1", st, 2)
            db_a, db_b, sa, sb = await self._dos(tmp_path, h)
            try:
                async def consumir(s: MemoryLinkService, x: str, r) -> str:  # noqa: ANN001
                    try:
                        await s.propose("s1", x, c, consuming=r.consumption)
                        return "propuesta"
                    except (ClarificationGoneError, ClarificationChangedError):
                        return "perdio"

                res = await asyncio.gather(consumir(sa, a, r1), consumir(sb, b, r2))
                assert sorted(res) == ["perdio", "propuesta"]
                e = await estado(h)
                assert len(e["propuestas"]) == 1 and e["aclaracion"] is None
                assert e["reserva"][0] == e["propuestas"][0][0]
            finally:
                await db_a.close()
                await db_b.close()

    async def test_dos_elecciones_gana_una(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b, c, d = await cuatro(h)
            st = await h.enlaces.begin_clarification("s1", (((a, 1), (b, 1)), ((c, 1), (d, 1))))
            db_a, db_b, sa, sb = await self._dos(tmp_path, h)
            try:
                res = await asyncio.gather(
                    sa.choose_in_clarification("s1", st, 1), sb.choose_in_clarification("s1", st, 2))
                assert sorted(x.kind for x in res) == ["advanced", "changed"]
                assert (await estado(h))["aclaracion"][1] == 1
            finally:
                await db_a.close()
                await db_b.close()

    async def test_sustituir_contra_elegir(self, tmp_path: Path) -> None:
        """Un turno cancela (id + versión) y crea otra; otro elige sobre la
        vieja. Sea cual sea el orden: a lo sumo una aclaración y su reserva
        es exactamente la suya (sin reservas huérfanas ni cruzadas)."""
        async with Arnes(tmp_path) as h:
            a, b, c, d = await cuatro(h)
            st = await h.enlaces.begin_clarification("s1", (((a, 1), (b, 1)), ((c, 1), (d, 1))))
            db_a, db_b, sa, sb = await self._dos(tmp_path, h)
            try:
                async def sustituir() -> str:
                    if not await sa.cancel_clarification("s1", st):
                        return "perdio"
                    await sa.begin_clarification("s1", (((a, 1), (b, 1)), ((d, 1),)))
                    return "sustituyo"

                res = await asyncio.gather(sustituir(), sb.choose_in_clarification("s1", st, 1))
                e = await estado(h)
                assert e["aclaracion"] is not None and e["reserva"][0] == e["aclaracion"][0]
                if res[0] == "sustituyo":
                    # La cancelación ganó: la elección vieja no encuentra su fila.
                    assert res[1].kind == "gone"
                else:
                    # La elección ganó: la cancelación (versión 0) no tocó nada
                    # y no se creó otra como si hubiera ganado.
                    assert res[1].kind == "advanced" and e["aclaracion"][1] == 1
            finally:
                await db_a.close()
                await db_b.close()
