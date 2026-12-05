"""Confirmar un duplicado no revienta ni deja la sesión atascada.

`propose` solo comprueba la deduplicación contra lo activo AL PROPONER. Si
entre proponer y confirmar se activa un recuerdo igual (otra sesión), o si una
corrección deja el texto igual al de OTRO recuerdo activo de la misma clase,
el índice único `idx_memories_dedup` rechaza la escritura. Antes eso salía
como `sqlite3.IntegrityError` crudo en cada «sí»: la propuesta seguía viva e
inconfirmable y su reserva bloqueaba nuevas propuestas en la sesión.

Ahora la confirmación consume la propuesta, libera la reserva, no escribe
ledger ni toca el recuerdo existente, y responde con `DuplicateMemoryError`.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from asuna.core.memory.models import DuplicateMemoryError, MemoryClass, Sensitivity
from asuna.llm.providers.fake import FakeProvider
from asuna.storage.repos.memories import MemoriesRepo
from test_memory_conversation import NOW as CONV_NOW, make_service
from test_memory_service import NOW, Clock, candidate, make_db, service_for
from test_memory_versioned_correction import make_active


async def _count(db, sql: str) -> int:  # noqa: ANN001
    row = await db.fetch_one(f"SELECT COUNT(*) AS n FROM {sql}")
    return row["n"]


class TestCrearDuplicadoEntreSesiones:
    async def test_segunda_confirmacion_consume_la_propuesta(self, tmp_path: Path) -> None:
        db = await make_db(tmp_path)
        try:
            svc = service_for(db, Clock(NOW))
            await svc.propose("s1", candidate())
            await svc.propose("s2", candidate())
            assert (await svc.confirm("s1")).kind == "activated"
            with pytest.raises(DuplicateMemoryError):
                await svc.confirm("s2")
            assert len(await MemoriesRepo(db).list_active("max")) == 1
            assert await _count(db, "memories WHERE status = 'proposed'") == 0
            assert await _count(db, "proposal_reservations WHERE session_id = 's2'") == 0
            assert await _count(db, "memory_confirm_ledger WHERE session_id = 's2'") == 0
            # Repetir el «sí» ya no encuentra nada que confirmar.
            with pytest.raises(Exception) as repetido:
                await svc.confirm("s2")
            assert "IntegrityError" not in type(repetido.value).__name__
        finally:
            await db.close()


class TestCorregirHaciaOtroRecuerdo:
    async def test_no_sobrescribe_y_libera_la_sesion(self, tmp_path: Path) -> None:
        db = await make_db(tmp_path)
        try:
            svc = service_for(db, Clock(NOW))
            await make_active(svc, db, "café sin azúcar", Sensitivity.EVERYDAY)
            b = await make_active(svc, db, "té verde por la tarde", Sensitivity.EVERYDAY)
            before = await MemoriesRepo(db).get("max", b)
            await svc.propose_correction("s1", b, "café sin azúcar")
            with pytest.raises(DuplicateMemoryError):
                await svc.confirm("s1")
            after = await MemoriesRepo(db).get("max", b)
            assert after.row_version == before.row_version
            assert after.content_ciphertext == before.content_ciphertext
            assert await _count(db, "memories WHERE status = 'proposed'") == 0
            assert await _count(db, "proposal_reservations") == 0
            assert await _count(db, "memory_confirm_ledger") == 0
            # La sesión queda libre para otra propuesta.
            outcome = await svc.propose("s1", candidate("pan integral"))
            assert outcome.stage == "preview"
        finally:
            await db.close()

    async def test_corregir_a_su_propio_texto_sigue_aplicando(self, tmp_path: Path) -> None:
        """El propio objetivo no cuenta como duplicado de sí mismo."""
        db = await make_db(tmp_path)
        try:
            svc = service_for(db, Clock(NOW))
            b = await make_active(svc, db, "té verde por la tarde", Sensitivity.EVERYDAY)
            await svc.propose_correction("s1", b, "Té verde por la tarde.")
            result = await svc.confirm("s1")
            assert result.kind == "activated"
            assert result.view.content == "Té verde por la tarde."
        finally:
            await db.close()

    async def test_otra_clase_no_es_duplicado(self, tmp_path: Path) -> None:
        db = await make_db(tmp_path)
        try:
            svc = service_for(db, Clock(NOW))
            await make_active(svc, db, "café sin azúcar", Sensitivity.EVERYDAY,
                              class_=MemoryClass.PREFERENCE)
            b = await make_active(svc, db, "té verde por la tarde", Sensitivity.EVERYDAY)
            await svc.propose_correction("s1", b, "café sin azúcar")
            assert (await svc.confirm("s1")).kind == "activated"
            assert len(await MemoriesRepo(db).list_active("max")) == 2
        finally:
            await db.close()


class TestConversacion:
    async def test_el_si_tardio_explica_el_duplicado(self, tmp_path: Path) -> None:
        db, conv, _ = await make_service(tmp_path, FakeProvider())
        try:
            await conv.handle("s1", "recuerda que me gusta el jazz", now=CONV_NOW)
            await conv.handle("s2", "recuerda que me gusta el jazz", now=CONV_NOW)
            assert (await conv.handle("s2", "sí", now=CONV_NOW)).text == "Listo, ya lo recuerdo."
            tardio = await conv.handle("s1", "sí", now=CONV_NOW)
            assert "Ya recuerdo algo igual" in tardio.text
            assert len(await MemoriesRepo(db).list_active("max")) == 1
            # Sin propuesta viva, otro «sí» ya no pasa por la confirmación.
            otra = await conv.handle("s1", "sí", now=CONV_NOW)
            assert "forma segura" not in otra.text
            assert len(await MemoriesRepo(db).list_active("max")) == 1
        finally:
            await db.close()
