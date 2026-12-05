"""Olvidar un recuerdo retira el registro de su confirmación reciente.

Si el usuario repite «sí» justo después de guardar, Shoko recuerda la operación
(M2-D3) respondiendo «Listo, ya lo recuerdo.». Para enlaces, olvidar un
extremo ya retiraba ese registro. Para recuerdos no: tras olvidar el recuerdo
recién guardado, repetir «sí» dentro de la ventana seguía respondiendo «Listo,
ya lo recuerdo.» aunque no quedara ningún recuerdo activo. Esa prosa afirma
vigencia sin comprobarla (contrato: «la evidencia es histórica, la prosa es
actual»). Ahora el olvido, individual o en bloque, retira en la misma
transacción los registros `memory_saved` / `memory_corrected` que apuntan al
recuerdo olvidado, y el «sí» sigue el flujo normal.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from asuna.core.memory.models import (
    CategoryGeneral,
    NoPendingProposalError,
    Sensitivity,
)
from asuna.llm.providers.fake import FakeProvider
from asuna.storage.repos.memories import MemoriesRepo
from test_memory_conversation import NOW as CONV_NOW, make_service
from test_memory_service import NOW, Clock, candidate, make_db, service_for
from test_memory_versioned_correction import make_active


async def _ledger(db, session_id: str) -> int:  # noqa: ANN001
    row = await db.fetch_one(
        "SELECT COUNT(*) AS n FROM memory_confirm_ledger WHERE session_id = ?",
        (session_id,),
    )
    return row["n"]


@pytest.mark.parametrize("modo", ["individual", "categoria"])
async def test_guardado_olvidado_no_se_reproduce(tmp_path: Path, modo: str) -> None:
    db = await make_db(tmp_path)
    try:
        svc = service_for(db, Clock(NOW))
        await svc.propose("s1", candidate())
        saved = await svc.confirm("s1")
        assert (await svc.confirm("s1")).replayed  # ventana vigente
        if modo == "individual":
            await svc.forget_by_id(saved.evidence.action_id, session_id="otra")
        else:
            assert await svc.forget_category(CategoryGeneral.COTIDIANO) == 1
        assert await _ledger(db, "s1") == 0
        with pytest.raises(NoPendingProposalError):
            await svc.confirm("s1")
    finally:
        await db.close()


async def test_correccion_olvidada_no_se_reproduce(tmp_path: Path) -> None:
    db = await make_db(tmp_path)
    try:
        svc = service_for(db, Clock(NOW))
        target = await make_active(svc, db, "té verde por la tarde", Sensitivity.EVERYDAY)
        await svc.propose_correction("s1", target, "té negro por la tarde")
        await svc.confirm("s1")
        assert await _ledger(db, "s1") == 1
        await svc.forget_by_id(target)
        assert await _ledger(db, "s1") == 0
    finally:
        await db.close()


async def test_olvidar_otro_recuerdo_conserva_el_registro(tmp_path: Path) -> None:
    db = await make_db(tmp_path)
    try:
        svc = service_for(db, Clock(NOW))
        otro = await make_active(svc, db, "té verde por la tarde", Sensitivity.EVERYDAY)
        await svc.propose("s1", candidate())
        await svc.confirm("s1")
        await svc.forget_by_id(otro)
        assert await _ledger(db, "s1") == 1
        assert (await svc.confirm("s1")).replayed
    finally:
        await db.close()


async def test_conversacion_no_afirma_recordar_lo_olvidado(tmp_path: Path) -> None:
    db, conv, mem = await make_service(tmp_path, FakeProvider())
    try:
        await conv.handle("s1", "recuerda que me gusta el jazz", now=CONV_NOW)
        assert (await conv.handle("s1", "sí", now=CONV_NOW)).text == "Listo, ya lo recuerdo."
        memory_id = (await MemoriesRepo(db).list_active("max"))[0].id
        await mem.forget_by_id(memory_id)  # p. ej. desde la vista de Memoria
        reply = await conv.handle("s1", "sí", now=CONV_NOW)
        assert reply.text != "Listo, ya lo recuerdo."
        assert reply.historical_memory_evidence == ()
        assert await MemoriesRepo(db).list_active("max") == []
    finally:
        await db.close()
