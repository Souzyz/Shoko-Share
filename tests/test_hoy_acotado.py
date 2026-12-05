"""PV-5 (consolidación pre-voz): la superficie Hoy consulta ACOTADO.

Defecto (riesgo R7 del registro): `get_today` obtenía TODOS los activos
(`list_reminders`, sin LIMIT), los descifraba uno a uno y filtraba en Python
los de hoy. Con miles de recordatorios activos, cada visita a Hoy —la
superficie de inicio— descifraba miles de sobres. Ahora la ventana del día se
consulta en SQL con LIMIT y el conteo real viaja aparte (línea honesta).
"""

from __future__ import annotations

from datetime import timedelta

import pytest

from asuna.core.reminders.service import LIMITE_HOY, ReminderTodayList
from asuna.security.crypto import FieldCrypto
from asuna.storage.repos.reminders import RemindersRepo
from asuna.storage.timefmt import to_utc_iso
from test_paginacion_fachada import filas_recordatorios
from test_paginacion_keyset import sembrar_recordatorios
from test_presentation_facade import KEY, NOW, make


def _contar_descifrados(rem, monkeypatch):  # noqa: ANN001, ANN202
    conteo = {"n": 0}
    original = rem._crypto.decrypt

    def contar(*a, **k):  # noqa: ANN001, ANN202
        conteo["n"] += 1
        return original(*a, **k)

    monkeypatch.setattr(rem._crypto, "decrypt", contar)
    return conteo


class TestHoyAcotado:
    @pytest.mark.asyncio
    async def test_get_today_descifra_solo_los_de_hoy(self, tmp_path, monkeypatch) -> None:  # noqa: ANN001
        db, facade, mem, rem, *_ = await make(tmp_path)
        # 3000 activos: 1500 entregados (sin próximo disparo), 30 de hoy y
        # 1470 próximos; más 5 terminados.
        await sembrar_recordatorios(
            db, FieldCrypto(KEY),
            filas_recordatorios(n_pend_vencidos=0, n_entregados=1500, n_hoy=30, n_prox=1470),
        )
        conteo = _contar_descifrados(rem, monkeypatch)
        dto = await facade.get_today()
        assert len(dto.proximos) == 30
        assert conteo["n"] == 30  # jamás los 3000
        assert dto.linea_contexto == "Tienes 30 recordatorios hoy."
        assert not dto.vacio
        # Orden del día: próximo disparo ascendente y luego id.
        claves = [(c.next_fire_iso, c.reminder_id) for c in dto.proximos]
        assert claves == sorted(claves)

    @pytest.mark.asyncio
    async def test_equivale_al_filtro_previo_incluidos_los_vencidos_de_hoy(self, tmp_path) -> None:  # noqa: ANN001
        db, facade, mem, rem, *_ = await make(tmp_path)
        await sembrar_recordatorios(db, FieldCrypto(KEY), filas_recordatorios())
        # Filtro previo (en Python sobre TODOS los activos): fecha local == hoy.
        zona = facade._zone
        hoy = NOW.astimezone(zona).date()
        esperados = [
            v.id for v in await rem.list_reminders(include_finished=False)
            if v.next_fire_utc is not None
            and v.next_fire_utc.astimezone(zona).date() == hoy
        ]
        assert len(esperados) == 60  # 30 vencidos de hoy + 30 de hoy
        cards = await facade.list_reminders_today()
        assert [c.reminder_id for c in cards] == esperados
        assert sum(1 for c in cards if c.atrasado) == 30

    @pytest.mark.asyncio
    async def test_tope_honesto(self, tmp_path) -> None:  # noqa: ANN001
        db, facade, mem, rem, *_ = await make(tmp_path)
        await sembrar_recordatorios(
            db, FieldCrypto(KEY),
            filas_recordatorios(n_pend_vencidos=0, n_entregados=0, n_hoy=250, n_prox=0),
        )
        dto = await facade.get_today()
        assert len(dto.proximos) == LIMITE_HOY == 200
        assert dto.linea_contexto == "Tienes 250 recordatorios hoy."

    @pytest.mark.asyncio
    async def test_vacio_y_sin_servicio(self, tmp_path) -> None:  # noqa: ANN001
        db, facade, mem, rem, *_ = await make(tmp_path)
        dto = await facade.get_today()
        assert dto.proximos == () and dto.vacio
        assert dto.linea_contexto.endswith("está tranquila.")

    @pytest.mark.asyncio
    async def test_repo_ventana_acotada_y_limites(self, tmp_path) -> None:  # noqa: ANN001
        db, facade, mem, rem, *_ = await make(tmp_path)
        ini, fin = rem._limites_de_hoy(NOW)
        filas = [
            {"id": "a0", "contenido": "en el limite inicial", "nf": ini, "status": "scheduled"},
            {"id": "a1", "contenido": "justo antes del fin", "nf": fin - timedelta(seconds=1), "status": "claimed"},
            {"id": "a2", "contenido": "en el fin (manana)", "nf": fin, "status": "scheduled"},
            {"id": "a3", "contenido": "ayer", "nf": ini - timedelta(seconds=1), "status": "scheduled"},
            {"id": "a4", "contenido": "sin proximo", "nf": None, "status": "delivered"},
            {"id": "a5", "contenido": "terminado hoy", "nf": NOW, "status": "completed"},
            {"id": "a6", "contenido": "hoy", "nf": NOW, "status": "delivered"},
        ]
        await sembrar_recordatorios(db, FieldCrypto(KEY), filas)
        repo = RemindersRepo(db)
        rows, total = await repo.list_active_in_window(
            ini_iso=to_utc_iso(ini), fin_iso=to_utc_iso(fin), limit=10
        )
        assert [r.id for r in rows] == ["a0", "a1", "a6"] or [r.id for r in rows] == ["a0", "a6", "a1"]
        assert total == 3
        acotado, total2 = await repo.list_active_in_window(
            ini_iso=to_utc_iso(ini), fin_iso=to_utc_iso(fin), limit=2
        )
        assert len(acotado) == 2 and total2 == 3
        with pytest.raises(ValueError):
            await repo.list_active_in_window(
                ini_iso=to_utc_iso(ini), fin_iso=to_utc_iso(fin), limit=0
            )

    def test_repr_sin_contenido(self) -> None:
        assert repr(ReminderTodayList()) == "ReminderTodayList(items=0, total=0)"
