"""M2-D3 correctivo · la purga oportunista, conectada a un punto productivo.

`purge_expired_confirm_ledger_on_conn` existía y estaba probada en directo,
pero **nadie la llamaba**: la entrega afirmaba una purga oportunista que no
estaba conectada. Estas regresiones fallan sobre `1b15d75` por conducta —la
fila vencida sobrevive— y usan las rutas REALES de confirmación, de
recuerdos y de enlaces.

Sin temporizadores ni tareas de fondo: la limpieza va dentro de la misma
transacción que registra una confirmación, así que se deshace con ella si
esa operación falla.
"""

from __future__ import annotations

import sqlite3
from datetime import timedelta
from pathlib import Path

import pytest

from test_memoria_m2c_aceptacion import Arnes
from test_memoria_m2d3_recuperacion import CAFE, GIMNASIO, guardar

from asuna.core.memory.models import MemoryCandidate, MemoryClass, ProvenanceKind
from asuna.storage.repos.memory_confirm_ledger import upsert_confirm_ledger_on_conn
from asuna.storage.timefmt import to_utc_iso

TTL = timedelta(minutes=10)


async def sesiones(h: Arnes) -> list[str]:
    filas = await h.db.fetch_all(
        "SELECT session_id FROM memory_confirm_ledger ORDER BY session_id")
    return [f[0] for f in filas]


async def sembrar(h: Arnes, sesion: str, owner: str = "max", vencida: bool = True) -> None:
    """Fila del ledger directa, vencida o vigente respecto a `h.clock.m`."""
    vence = h.clock.m - timedelta(minutes=1) if vencida else h.clock.m + TTL
    await h.db.execute(
        "INSERT INTO memory_confirm_ledger (owner_id, session_id, proposal_id,"
        " action_kind, action_id, occurred_at, expires_at)"
        " VALUES (?, ?, 'p', 'memory_saved', 'a', ?, ?)",
        (owner, sesion, to_utc_iso(h.clock.m - TTL), to_utc_iso(vence)))


class TestPurgaPorLaRutaDeRecuerdos:
    async def test_confirmar_un_recuerdo_barre_las_vencidas(self, tmp_path: Path) -> None:
        """Reproducción de Pixel: confirmar en `old`, avanzar once minutos y
        confirmar en `new` dejaba las DOS filas, incluida la vencida."""
        async with Arnes(tmp_path) as h:
            await guardar(h, CAFE, sesion="old")
            assert await sesiones(h) == ["old"]
            h.clock.m += timedelta(minutes=11)
            await guardar(h, GIMNASIO, sesion="new")
            assert await sesiones(h) == ["new"]

    async def test_las_vigentes_se_conservan(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            await guardar(h, CAFE, sesion="viva")
            h.clock.m += timedelta(minutes=2)          # sigue vigente
            await guardar(h, GIMNASIO, sesion="new")
            assert await sesiones(h) == ["new", "viva"]

    async def test_no_toca_a_otro_propietario(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            await sembrar(h, "ajena", owner="otra", vencida=True)
            await guardar(h, CAFE, sesion="new")
            filas = await h.db.fetch_all(
                "SELECT owner_id, session_id FROM memory_confirm_ledger ORDER BY owner_id")
            assert [tuple(f) for f in filas] == [("max", "new"), ("otra", "ajena")]

    async def test_una_correccion_tambien_barre(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            mid = await guardar(h, CAFE, sesion="s1")
            h.clock.m += timedelta(minutes=11)
            await h.memorias.propose_correction("s2", mid, "me gusta el cafe con leche")
            r = await h.memorias.confirm("s2")
            if r.kind == "reinforced_needed":
                await h.memorias.confirm("s2")
            assert await sesiones(h) == ["s2"]


class TestPurgaPorLaRutaDeEnlaces:
    async def test_confirmar_un_enlace_barre_las_vencidas(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a = await h.recuerdo("me gusta estudiar por las mananas")
            b = await h.recuerdo("mi horario de trabajo es de nueve a seis")
            await sembrar(h, "old", vencida=True)
            await sembrar(h, "viva", vencida=False)
            await h.enlaces.propose("s1", a, b)
            assert (await h.enlaces.confirm("s1")).evidence is not None
            assert await sesiones(h) == ["s1", "viva"]

    async def test_reconfirmar_tambien_barre(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a = await h.recuerdo("me gusta estudiar por las mananas")
            b = await h.recuerdo("mi horario de trabajo es de nueve a seis")
            lid = await h.enlazar_por_servicio(a, b)
            await h.corregir(a, "me gusta estudiar por las tardes")
            await sembrar(h, "old", vencida=True)
            await h.enlaces.propose_reconfirmation("s2", lid)
            assert (await h.enlaces.confirm("s2")).evidence is not None
            assert "old" not in await sesiones(h)


class TestReversionConjunta:
    async def test_si_falla_la_operacion_que_la_dispara_no_se_purga(
        self, tmp_path: Path
    ) -> None:
        """La limpieza va dentro de la transacción que registra la
        confirmación: si esa transacción se deshace, la fila vencida sigue."""
        async with Arnes(tmp_path) as h:
            await sembrar(h, "old", vencida=True)
            assert await sesiones(h) == ["old"]

            def transaccion_que_falla(conn: sqlite3.Connection) -> None:
                from asuna.storage.db import transaction
                with transaction(conn, immediate=True):
                    upsert_confirm_ledger_on_conn(
                        conn, "max", "s1", "p1", "memory_saved", "a1",
                        h.clock.m, h.clock.m + TTL)
                    raise RuntimeError("la operación que dispara la limpieza falla")

            with pytest.raises(RuntimeError):
                await h.db.run(transaccion_que_falla)
            assert await sesiones(h) == ["old"]  # ni purga ni registro nuevo

    async def test_una_propuesta_que_no_llega_a_confirmarse_no_purga(
        self, tmp_path: Path
    ) -> None:
        """Solo una confirmación consumada limpia. Proponer y rechazar cierra
        la ventana de esa sesión (M2-D3 b) pero no barre las vencidas de
        otras: nada se limpia sin un registro nuevo."""
        async with Arnes(tmp_path) as h:
            await sembrar(h, "old", vencida=True)
            await h.memorias.propose("s1", MemoryCandidate(
                content=CAFE, memory_class=MemoryClass.PREFERENCE,
                provenance_kind=ProvenanceKind.EXPLICIT_REQUEST))
            await h.memorias.reject("s1")
            assert await sesiones(h) == ["old"]
