"""Olvidar un recuerdo con una corrección pendiente libera también su reserva.

La propuesta de corrección apunta al recuerdo por `target_id` (ON DELETE
CASCADE): al olvidarlo, la fila de la propuesta desaparece, pero su reserva en
`proposal_reservations` quedaba viva hasta caducar. Mientras tanto la sesión
decía «Ya hay una propuesta pendiente… dime sí o no», el «sí» respondía que no
había nada que confirmar, «no»/«cancela» no liberaban nada y tampoco podía
proponerse otro recuerdo ni un recordatorio (la reserva es compartida).
"""

from __future__ import annotations

from datetime import timedelta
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


async def _reservations(db, session_id: str) -> int:  # noqa: ANN001
    row = await db.fetch_one(
        "SELECT COUNT(*) AS n FROM proposal_reservations WHERE session_id = ?",
        (session_id,),
    )
    return row["n"]


async def _forget_by_id(svc, db, memory_id):  # noqa: ANN001
    await svc.forget_by_id(memory_id)


async def _forget_category(svc, db, memory_id):  # noqa: ANN001
    assert await svc.forget_category(CategoryGeneral.COTIDIANO) == 1


async def _forget_period(svc, db, memory_id):  # noqa: ANN001
    assert await svc.forget_period(NOW - timedelta(days=1), NOW + timedelta(days=1)) == 1


@pytest.mark.parametrize(
    "forget", [_forget_by_id, _forget_category, _forget_period],
    ids=["individual", "categoria", "periodo"],
)
async def test_olvido_libera_la_reserva_de_la_correccion(
    tmp_path: Path, forget
) -> None:  # noqa: ANN001
    db = await make_db(tmp_path)
    try:
        svc = service_for(db, Clock(NOW))
        target = await make_active(svc, db, "té verde por la tarde", Sensitivity.EVERYDAY)
        await svc.propose_correction("s1", target, "té negro por la tarde")
        assert await _reservations(db, "s1") == 1

        await forget(svc, db, target)

        assert await MemoriesRepo(db).list_active("max") == []
        assert await _reservations(db, "s1") == 0
        with pytest.raises(NoPendingProposalError):
            await svc.confirm("s1")
        # La sesión puede proponer de inmediato, sin esperar a que caduque.
        assert (await svc.propose("s1", candidate("pan integral"))).stage == "preview"
    finally:
        await db.close()


async def test_no_libera_reservas_ajenas(tmp_path: Path) -> None:
    """Solo se liberan las reservas de correcciones del recuerdo olvidado."""
    db = await make_db(tmp_path)
    try:
        svc = service_for(db, Clock(NOW))
        olvidado = await make_active(svc, db, "té verde por la tarde", Sensitivity.EVERYDAY)
        otro = await make_active(svc, db, "clases de guitarra los martes", Sensitivity.EVERYDAY)
        await svc.propose_correction("s1", olvidado, "té negro por la tarde")
        await svc.propose_correction("s2", otro, "clases de guitarra los jueves")
        await svc.forget_by_id(olvidado)
        assert await _reservations(db, "s1") == 0
        assert await _reservations(db, "s2") == 1
        assert (await svc.confirm("s2")).kind == "activated"
    finally:
        await db.close()


async def test_conversacion_no_pide_confirmar_algo_inexistente(tmp_path: Path) -> None:
    db, conv, mem = await make_service(tmp_path, FakeProvider())
    try:
        # Recuerdo ya activo, sin gastar el cupo de dos propuestas por hora.
        memory_id = await make_active(mem, db, "me gusta el jazz", Sensitivity.EVERYDAY)
        await mem.propose_correction("s1", memory_id, "me gusta el blues")
        await mem.forget_by_id(memory_id)  # p. ej. desde la vista de Memoria
        reply = await conv.handle("s1", "recuerda que corro los jueves", now=CONV_NOW)
        assert "Ya hay una propuesta pendiente" not in reply.text
        assert "¿Quieres que lo recuerde?" in reply.text
    finally:
        await db.close()
