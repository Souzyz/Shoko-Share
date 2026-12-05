"""C2 — Endurecimiento de los flujos conversacionales de memoria.

Una selección/tarjeta vieja jamás muta una versión nueva, ni revela el
contenido de una corrección posterior. Reutiliza la maquinaria auditada de
selecciones/reservas con validación atómica por versión. Sin proveedor ni red.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from asuna.core.memory.capability import MemoryCapability
from asuna.core.memory.intent import classify_memory_intent
from asuna.core.memory.models import (
    MemoryCandidate,
    MemoryClass,
    ProvenanceKind,
)
from asuna.core.memory.service import MemoryService
from asuna.security.crypto import FieldCrypto
from asuna.security.keyed_digest import KeyedDigest
from asuna.security.secrets import generate_master_key
from asuna.storage.db import Database
from asuna.storage.migrations_runner import apply_migrations
from asuna.storage.repos.memories import MemoriesRepo
from asuna.storage.repos.memory_exclusions import MemoryExclusionsRepo
from asuna.storage.repos.memory_selections import MemorySelectionsRepo
from asuna.storage.repos.proposal_reservations import ProposalReservationsRepo

NOW = datetime(2026, 7, 22, 16, 0, 0, tzinfo=timezone.utc)
KEY = generate_master_key().encode("ascii")
NEW_TRAP = "CORREGIDO-NUEVO-SECRETO"


class Clock:
    def __init__(self, m: datetime) -> None:
        self.m = m

    def __call__(self) -> datetime:
        return self.m

    def advance(self, **k: int) -> None:
        self.m = self.m + timedelta(**k)


async def make(tmp_path: Path):
    db = Database(tmp_path / "asuna.db")
    await apply_migrations(db)
    clock = Clock(NOW)
    svc = MemoryService(
        MemoriesRepo(db), MemoryExclusionsRepo(db),
        ProposalReservationsRepo(db), FieldCrypto(KEY), KeyedDigest(KEY),
        owner_id="max", selections=MemorySelectionsRepo(db),
        proposal_ttl_minutes=10, max_proposals_per_hour=20, clock=clock,
    )
    return db, svc, MemoryCapability(svc, "max"), clock


async def save(svc: MemoryService, session: str, content: str, class_) -> str:
    await svc.propose(session, MemoryCandidate(
        content=content, memory_class=class_,
        provenance_kind=ProvenanceKind.EXPLICIT_REQUEST,
    ))
    r = await svc.confirm(session)
    if r.kind == "reinforced_needed":
        r = await svc.confirm(session)
    return r.view.id


async def intent(cap, session, text):
    return await cap.handle_intent(session, classify_memory_intent(text))


async def correct_out_of_band(
    svc: MemoryService, session: str, target_id: str, new_content: str
) -> None:
    """Aplica una corrección real (cambia contenido y sube row_version) por
    una vía independiente, simulando que el recuerdo cambió tras la selección."""
    await svc.propose_correction(session, target_id, new_content)
    r = await svc.confirm(session)
    if r.kind == "reinforced_needed":
        await svc.confirm(session)


class TestForgetStaleSelection:
    async def test_forget_after_correction_is_stale_and_keeps_memory(
        self, tmp_path: Path
    ) -> None:
        db, svc, cap, clock = await make(tmp_path)
        try:
            mid = await save(svc, "sx", "Leo cumple el 15", MemoryClass.PERSON)
            # Selección de olvido (un candidato → awaiting_confirm).
            started = await intent(cap, "s1", "olvida lo de Leo")
            assert "¿Lo olvido?" in started.text
            # El recuerdo cambia (corrección real) por otra vía.
            await correct_out_of_band(svc, "sother", mid, "Leo cumple el 16")
            # Confirmar el olvido con la selección VIEJA: no borra nada.
            done = await cap.handle_followup("s1", "sí")
            assert "cambió" in done.text or "no existe" in done.text
            assert len(done.evidence) == 0
            # El recuerdo sigue vivo con el contenido nuevo.
            assert await MemoriesRepo(db).get("max", mid) is not None
            assert (await svc._view(mid)).content == "Leo cumple el 16"
        finally:
            await db.close()


class TestShowStaleSelection:
    async def test_show_after_correction_does_not_reveal_new_version(
        self, tmp_path: Path
    ) -> None:
        db, svc, cap, clock = await make(tmp_path)
        try:
            mid = await save(
                svc, "sx", "vivo en la calle Reforma 100",
                MemoryClass.PRACTICAL_FACT,  # private → pide confirmación
            )
            r = await intent(cap, "s1", "muéstrame lo de Reforma")
            assert "sensible" in r.text  # aún no revela
            # Corrección real (nuevo contenido sensible) por otra vía.
            await correct_out_of_band(
                svc, "sother", mid, f"mi nueva direccion es {NEW_TRAP}"
            )
            # Confirmar con la selección VIEJA: obsoleto, jamás revela lo nuevo.
            shown = await cap.handle_followup("s1", "sí")
            assert "cambió" in shown.text
            assert NEW_TRAP not in shown.text
            assert "Reforma" not in shown.text
        finally:
            await db.close()


class TestChoiceStaleCandidate:
    async def test_choice_of_changed_candidate_is_stale(
        self, tmp_path: Path
    ) -> None:
        db, svc, cap, clock = await make(tmp_path)
        try:
            mid1 = await save(svc, "sx", "correr en el parque", MemoryClass.ROUTINE)
            await save(svc, "sy", "correr un maratón", MemoryClass.PROJECT)
            listed = await intent(cap, "s1", "olvida lo de correr")
            assert "1." in listed.text and "2." in listed.text
            # Posición real de mid1 en la lista (el orden es por id, no fijo).
            sel = await svc.get_selection("s1")
            idx = next(
                i for i, c in enumerate(sel.candidates, start=1) if c.id == mid1
            )
            # Ese candidato cambia de versión antes de elegirlo.
            await correct_out_of_band(svc, "sother", mid1, "correr por la mañana")
            chosen = await cap.handle_followup("s1", str(idx))
            assert "cambiaron" in chosen.text or "no existe" in chosen.text
            # No se olvidó nada por la elección obsoleta.
            assert await MemoriesRepo(db).get("max", mid1) is not None
            assert await svc.get_selection("s1") is None  # selección cancelada
        finally:
            await db.close()

    async def test_choice_of_unchanged_candidate_proceeds(
        self, tmp_path: Path
    ) -> None:
        db, svc, cap, clock = await make(tmp_path)
        try:
            await save(svc, "sx", "correr en el parque", MemoryClass.ROUTINE)
            await save(svc, "sy", "correr un maratón", MemoryClass.PROJECT)
            await intent(cap, "s1", "olvida lo de correr")
            chosen = await cap.handle_followup("s1", "2")
            assert "¿Lo olvido?" in chosen.text  # avanzó a confirmar
            done = await cap.handle_followup("s1", "sí")
            assert done.text == "Listo, lo olvidé."
        finally:
            await db.close()
