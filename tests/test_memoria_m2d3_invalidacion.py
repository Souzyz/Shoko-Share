"""M2-D3 b · crear una interacción cierra la ventana del «sí» anterior.

Regresión: hasta `2cb7122` solo la propuesta de ENLACE y la aclaración
borraban el ledger al crearse. Recuerdo, corrección, selección y
recordatorio no lo hacían: mientras su propuesta vivía, `replay_available`
daba False solo porque comprueba `_pending` —la reserva única tapando el
problema—, y **al rechazarla la ventana se reabría**. Reserva ≠
invalidación.

La invalidación va ahora en `ProposalReservationsRepo.reserve`, el único
punto por el que pasan las siete rutas de creación, dentro de su
`BEGIN IMMEDIATE`: éxito cierra, sesión ocupada no borra, `insert_fn` que
lanza revierte también el borrado, y rechazar después no recupera nada.

Estas pruebas fallan en el padre por CONDUCTA: la API que usan ya existe.
"""

from __future__ import annotations

import sqlite3
from datetime import timedelta
from pathlib import Path

import pytest

from test_memoria_m2c_aceptacion import BASE, Arnes
from test_memoria_m2d3_recuperacion import CAFE, GIMNASIO, guardar, proponer

from asuna.core.memory.models import Sensitivity
from asuna.storage.repos.proposal_reservations import ProposalReservationsRepo

TTL = timedelta(minutes=10)


async def hay_ventana(h: Arnes, sesion: str = "s1") -> bool:
    fila = await h.db.fetch_one(
        "SELECT 1 FROM memory_confirm_ledger WHERE session_id = ?", (sesion,))
    return fila is not None


class TestCrearCierraLaVentana:
    """Cada tipo de interacción nueva cierra la ventana AL CREARSE, no solo
    mientras vive: rechazarla después no la recupera."""

    async def test_propuesta_de_recuerdo(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            await guardar(h, CAFE)
            assert await hay_ventana(h)
            await proponer(h, GIMNASIO)
            assert not await hay_ventana(h)
            await h.memorias.reject("s1")
            assert not await hay_ventana(h)
            assert await h.memorias.replay_available("s1") is False

    async def test_propuesta_de_correccion(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            mid = await guardar(h, CAFE)
            assert await hay_ventana(h)
            await h.memorias.propose_correction("s1", mid, "me gusta el cafe con leche")
            assert not await hay_ventana(h)
            await h.memorias.reject("s1")
            assert not await hay_ventana(h)

    async def test_seleccion_de_recuerdos(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            await guardar(h, CAFE)
            refs = await h.memorias.resolve("cafe", allowed=tuple(Sensitivity))
            assert refs and await hay_ventana(h)
            assert await h.memorias.create_selection("s1", "show", refs, stage="awaiting_choice")
            assert not await hay_ventana(h)

    async def test_propuesta_de_recordatorio(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            await guardar(h, CAFE)
            assert await hay_ventana(h)
            reservado = await ProposalReservationsRepo(h.db).reserve(
                "max", "s1", "reminder", "rec-1", h.clock.m, h.clock.m + TTL,
                insert_fn=lambda conn: None)
            assert reservado and not await hay_ventana(h)

    async def test_propuesta_de_enlace(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a = await h.recuerdo("clases de guitarra los martes")
            b = await h.recuerdo("mi horario de trabajo es de nueve a seis")
            await guardar(h, CAFE)
            assert await hay_ventana(h)
            await h.enlaces.propose("s1", a, b)
            assert not await hay_ventana(h)
            assert await h.enlaces.reject("s1")
            assert not await hay_ventana(h)


class TestLaCreacionQueNoOcurreNoBorra:
    async def test_sesion_ocupada_no_borra_la_ventana(self, tmp_path: Path) -> None:
        """La reserva se rechaza ANTES del borrado: nada se creó, así que la
        ventana anterior sigue en pie."""
        async with Arnes(tmp_path) as h:
            reservas = ProposalReservationsRepo(h.db)
            await guardar(h, CAFE, sesion="s1")
            # Otra sesión ocupa la suya; en s1 dejamos la ventana y una reserva.
            assert await reservas.reserve(
                "max", "s1", "reminder", "rec-1", h.clock.m, h.clock.m + TTL,
                insert_fn=lambda conn: None)
            # Ahora s1 está ocupada: el segundo intento no reserva ni borra.
            antes = [tuple(f) for f in await h.db.fetch_all("SELECT * FROM memory_confirm_ledger")]
            assert await reservas.reserve(
                "max", "s1", "reminder", "rec-2", h.clock.m, h.clock.m + TTL,
                insert_fn=lambda conn: None) is False
            assert [tuple(f) for f in await h.db.fetch_all(
                "SELECT * FROM memory_confirm_ledger")] == antes

    async def test_un_insert_que_lanza_revierte_tambien_el_borrado(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            await guardar(h, CAFE)
            antes = [tuple(f) for f in await h.db.fetch_all("SELECT * FROM memory_confirm_ledger")]
            assert antes

            def estalla(conn: sqlite3.Connection) -> None:
                raise RuntimeError("fallo al insertar la interacción")

            with pytest.raises(RuntimeError):
                await ProposalReservationsRepo(h.db).reserve(
                    "max", "s1", "reminder", "rec-1", h.clock.m, h.clock.m + TTL,
                    insert_fn=estalla)
            # Ni reserva ni borrado: la ventana sigue exactamente igual.
            assert [tuple(f) for f in await h.db.fetch_all(
                "SELECT * FROM memory_confirm_ledger")] == antes
            assert await h.db.fetch_one("SELECT 1 FROM proposal_reservations") is None
            assert await h.memorias.replay_available("s1") is True


class TestAlcance:
    async def test_solo_afecta_a_su_sesion(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            await guardar(h, CAFE, sesion="s1")
            await guardar(h, GIMNASIO, sesion="s2")
            await proponer(h, "otra cosa", sesion="s2")
            assert await hay_ventana(h, "s1") and not await hay_ventana(h, "s2")

    async def test_solo_afecta_a_su_propietario(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            await guardar(h, CAFE, sesion="s1")
            assert await ProposalReservationsRepo(h.db).reserve(
                "otra", "s1", "reminder", "rec-1", h.clock.m, h.clock.m + TTL,
                insert_fn=lambda conn: None)
            assert await hay_ventana(h, "s1")

    async def test_una_correccion_desde_otra_sesion_no_cierra_la_ventana(
        self, tmp_path: Path
    ) -> None:
        """Corregir un extremo desde OTRA sesión no es una interacción nueva
        en esta: la ventana de `s1` sigue abierta. Lo que la cierra es una
        interacción nueva de la MISMA sesión."""
        async with Arnes(tmp_path) as h:
            mid = await guardar(h, CAFE, sesion="s1")
            await h.memorias.propose_correction("otra", mid, "me gusta el cafe con leche")
            await h.memorias.confirm("otra")
            assert await hay_ventana(h, "s1")
            assert await h.memorias.replay_available("s1") is True
            # Y en la misma sesión sí la cierra.
            await proponer(h, GIMNASIO, sesion="s1")
            assert not await hay_ventana(h, "s1")


class TestElConsumoDeAclaracionMantieneSuBorrado:
    async def test_consumir_una_aclaracion_cierra_la_ventana(self, tmp_path: Path) -> None:
        """La ruta que consume una aclaración NO pasa por `reserve`: abre su
        propia transacción, así que conserva su borrado propio."""
        async with Arnes(tmp_path) as h:
            a = await h.recuerdo("clases de guitarra los martes", minutos=2)
            b = await h.recuerdo("clases de ingles los jueves", minutos=1)
            c = await h.recuerdo("mi horario de trabajo es de nueve a seis")
            estado = await h.enlaces.begin_clarification("s1", (((a, 1), (b, 1)), ((c, 1),)))
            eleccion = await h.enlaces.choose_in_clarification("s1", estado, 1)
            assert eleccion.kind == "complete"
            # Se cuela una ventana entre elegir y consumir.
            def escribir(conn: sqlite3.Connection) -> None:
                conn.execute(
                    "INSERT INTO memory_confirm_ledger (owner_id, session_id, proposal_id,"
                    " action_kind, action_id, occurred_at, expires_at)"
                    " VALUES ('max', 's1', 'p', 'memory_saved', 'a', ?, ?)",
                    ("2026-07-22T16:00:00+00:00", "2026-07-22T16:10:00+00:00"))
            await h.db.run(escribir)
            assert await hay_ventana(h)
            await h.enlaces.propose("s1", a, c, consuming=eleccion.consumption)
            assert not await hay_ventana(h)


class TestTodosLosCreadoresPasanPorLaReserva:
    def test_enumeracion(self) -> None:
        """Invariante: todo creador o pasa por `reserve` (que invalida) o
        borra el ledger en su propia transacción. Si aparece una llamada
        nueva, esta prueba obliga a revisarla."""
        import pathlib
        from _proposal_reservations_audit import reservation_calls
        raiz = pathlib.Path(__file__).resolve().parent.parent / "src"
        llamadas = []
        for py in raiz.rglob("*.py"):
            relative = py.relative_to(raiz)
            for call in reservation_calls(py.read_text(encoding="utf-8"),
                                          ".".join(relative.with_suffix("").parts)):
                if call.kind != "other":
                    llamadas.append(relative.as_posix())
        assert sorted(llamadas) == [
            "asuna/core/memory/links.py",
            "asuna/core/memory/links.py",
            "asuna/core/memory/service.py",
            "asuna/core/memory/service.py",
            "asuna/core/memory/service.py",
            "asuna/core/reminders/service.py",
            # Manos (2026-09-22): su propuesta pasa por `reserve` (dominio
            # «hands»), así que invalida el ledger como las demás.
            "asuna/hands/service.py",
            "asuna/storage/repos/memory_selections.py",
        ], llamadas
        # Y el único creador que NO pasa por ahí borra el ledger él mismo.
        links = (raiz / "asuna/core/memory/links.py").read_text(encoding="utf-8")
        assert links.count("delete_confirm_ledger_on_conn(conn, self._owner, session_id)") >= 1
        assert "def consume(" in links
