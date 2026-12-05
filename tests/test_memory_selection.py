"""Flujos completos de resolución (#N), corrección y olvido conversacional
con selección pendiente persistida, coordinada con la reserva global."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from asuna.core.memory.capability import MemoryCapability
from asuna.core.memory.intent import classify_memory_intent
from asuna.core.memory.models import MemoryCandidate, MemoryClass, ProvenanceKind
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
TRAP = "SECRETO-SELECCION"


class Clock:
    def __init__(self, m: datetime) -> None:
        self.m = m

    def __call__(self) -> datetime:
        return self.m

    def advance(self, **k: int) -> None:
        self.m = self.m + timedelta(**k)


async def make(tmp_path: Path, name: str = "asuna.db"):
    db = Database(tmp_path / name)
    await apply_migrations(db)
    clock = Clock(NOW)
    svc = MemoryService(
        MemoriesRepo(db), MemoryExclusionsRepo(db),
        ProposalReservationsRepo(db), FieldCrypto(KEY), KeyedDigest(KEY),
        owner_id="max", selections=MemorySelectionsRepo(db),
        proposal_ttl_minutes=10, clock=clock,
    )
    cap = MemoryCapability(svc, "max")
    return db, svc, cap, clock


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


class TestResolutionCardinality:
    async def test_zero_is_honest_no_selection(self, tmp_path: Path) -> None:
        db, svc, cap, clock = await make(tmp_path)
        try:
            r = await intent(cap, "s1", "olvida lo de dragones")
            assert "No tengo nada" in r.text
            assert await svc.get_selection("s1") is None
        finally:
            await db.close()

    async def test_one_goes_direct(self, tmp_path: Path) -> None:
        db, svc, cap, clock = await make(tmp_path)
        try:
            await save(svc, "sx", "correr en el parque", MemoryClass.ROUTINE)
            r = await intent(cap, "s1", "olvida lo de correr")
            assert "¿Lo olvido?" in r.text  # va directo a confirmar
        finally:
            await db.close()

    async def test_multiple_numbered_list_and_choice(
        self, tmp_path: Path
    ) -> None:
        db, svc, cap, clock = await make(tmp_path)
        try:
            await save(svc, "sx", "correr en el parque", MemoryClass.ROUTINE)
            await save(svc, "sy", "correr un maratón", MemoryClass.PROJECT)
            r = await intent(cap, "s1", "olvida lo de correr")
            assert "1." in r.text and "2." in r.text
            sel = await svc.get_selection("s1")
            assert sel is not None and sel.stage == "awaiting_choice"
            # #2 → va a confirmar el segundo.
            chosen = await cap.handle_followup("s1", "2")
            assert "¿Lo olvido?" in chosen.text
        finally:
            await db.close()

    async def test_out_of_range_and_invalid(self, tmp_path: Path) -> None:
        db, svc, cap, clock = await make(tmp_path)
        try:
            await save(svc, "sx", "correr en el parque", MemoryClass.ROUTINE)
            await save(svc, "sy", "correr un maratón", MemoryClass.PROJECT)
            await intent(cap, "s1", "olvida lo de correr")
            out = await cap.handle_followup("s1", "9")
            assert "entre 1 y 2" in out.text
            bad = await cap.handle_followup("s1", "no es número")
            assert "número" in bad.text
        finally:
            await db.close()

    async def test_cancel(self, tmp_path: Path) -> None:
        db, svc, cap, clock = await make(tmp_path)
        try:
            await save(svc, "sx", "correr en el parque", MemoryClass.ROUTINE)
            await save(svc, "sy", "correr un maratón", MemoryClass.PROJECT)
            await intent(cap, "s1", "olvida lo de correr")
            r = await cap.handle_followup("s1", "cancela")
            assert "lo dejo así" in r.text
            assert await svc.get_selection("s1") is None
            # Reserva liberada: no queda reserva viva para la sesión.
            assert await db.fetch_all(
                "SELECT * FROM proposal_reservations WHERE session_id = 's1'"
            ) == []
        finally:
            await db.close()


class TestExpiryAndConcurrency:
    async def test_selection_expires(self, tmp_path: Path) -> None:
        db, svc, cap, clock = await make(tmp_path)
        try:
            await save(svc, "sx", "correr aquí", MemoryClass.ROUTINE)
            await save(svc, "sy", "correr allá", MemoryClass.PROJECT)
            await intent(cap, "s1", "olvida lo de correr")
            clock.advance(minutes=11)
            assert await svc.get_selection("s1") is None
            # Expirada: un "2" ya no actúa como elección.
            r = await cap.handle_followup("s1", "2")
            assert "pendiente" in r.text.lower() or "No hay" in r.text
        finally:
            await db.close()

    async def test_two_processes_one_selection(self, tmp_path: Path) -> None:
        path = tmp_path / "asuna.db"
        setup = Database(path)
        await apply_migrations(setup)
        # Sembrar dos candidatos.
        svc0 = MemoryService(
            MemoriesRepo(setup), MemoryExclusionsRepo(setup),
            ProposalReservationsRepo(setup), FieldCrypto(KEY), KeyedDigest(KEY),
            owner_id="max", selections=MemorySelectionsRepo(setup),
            clock=Clock(NOW),
        )
        await save(svc0, "sx", "correr aquí", MemoryClass.ROUTINE)
        await save(svc0, "sy", "correr allá", MemoryClass.PROJECT)
        await setup.close()
        db_a, db_b = Database(path), Database(path)
        try:
            cap_a = MemoryCapability(MemoryService(
                MemoriesRepo(db_a), MemoryExclusionsRepo(db_a),
                ProposalReservationsRepo(db_a), FieldCrypto(KEY), KeyedDigest(KEY),
                owner_id="max", selections=MemorySelectionsRepo(db_a), clock=Clock(NOW),
            ), "max")
            cap_b = MemoryCapability(MemoryService(
                MemoriesRepo(db_b), MemoryExclusionsRepo(db_b),
                ProposalReservationsRepo(db_b), FieldCrypto(KEY), KeyedDigest(KEY),
                owner_id="max", selections=MemorySelectionsRepo(db_b), clock=Clock(NOW),
            ), "max")
            results = await asyncio.gather(
                intent(cap_a, "s1", "olvida lo de correr"),
                intent(cap_b, "s1", "corrige lo de correr"),
            )
            # Solo una selección pudo crearse (misma sesión).
            texts = [r.text for r in results]
            occupied = sum("pendiente" in t.lower() for t in texts)
            assert occupied == 1
        finally:
            await db_a.close()
            await db_b.close()

    async def test_isolation_by_owner(self, tmp_path: Path) -> None:
        db, svc, cap, clock = await make(tmp_path)
        try:
            ana_svc = MemoryService(
                MemoriesRepo(db), MemoryExclusionsRepo(db),
                ProposalReservationsRepo(db), FieldCrypto(KEY), KeyedDigest(KEY),
                owner_id="ana", selections=MemorySelectionsRepo(db), clock=clock,
            )
            await save(svc, "sx", "correr max", MemoryClass.ROUTINE)
            # ana no encuentra el recuerdo de max.
            ana_cap = MemoryCapability(ana_svc, "ana")
            r = await intent(ana_cap, "s1", "olvida lo de correr")
            assert "No tengo nada" in r.text
        finally:
            await db.close()

    async def test_coordination_blocks_reminder(self, tmp_path: Path) -> None:
        from asuna.core.reminders.service import (
            PendingProposalExistsError, ReminderService,
        )
        from asuna.storage.repos.pending_actions import PendingActionsRepo
        from asuna.storage.repos.reminders import RemindersRepo

        db, svc, cap, clock = await make(tmp_path)
        try:
            await save(svc, "sx", "correr aquí", MemoryClass.ROUTINE)
            await save(svc, "sy", "correr allá", MemoryClass.PROJECT)
            await intent(cap, "s1", "olvida lo de correr")  # selección viva
            rem = ReminderService(
                RemindersRepo(db), PendingActionsRepo(db), FieldCrypto(KEY),
                timezone_name="America/Mexico_City", owner_id="max",
                reservations=ProposalReservationsRepo(db), clock=clock,
            )
            with pytest.raises(PendingProposalExistsError):
                await rem.propose("s1", "pagar la luz mañana a las 9 am")
        finally:
            await db.close()


class TestCorrectionFlow:
    async def test_full_correction_normal(self, tmp_path: Path) -> None:
        db, svc, cap, clock = await make(tmp_path)
        try:
            mid = await save(svc, "sx", "Leo cumple el 15", MemoryClass.PERSON)
            r1 = await intent(cap, "s1", "corrige lo de Leo")
            assert "¿Cómo debería quedar?" in r1.text
            r2 = await cap.handle_followup("s1", "Leo cumple el 16")
            assert "¿Confirmo la corrección?" in r2.text
            r3 = await cap.handle_followup("s1", "sí")
            assert r3.text == "Listo, lo corregí."
            assert len(r3.evidence) == 1
            assert (await svc._view(mid)).content == "Leo cumple el 16"
        finally:
            await db.close()

    async def test_correction_reinforced(self, tmp_path: Path) -> None:
        db, svc, cap, clock = await make(tmp_path)
        try:
            mid = await save(svc, "sx", "Leo cumple el 15", MemoryClass.PERSON)
            await intent(cap, "s1", "corrige lo de Leo")
            # Nuevo contenido sensible → confirmación reforzada.
            r2 = await cap.handle_followup(
                "s1", "Leo me debe mucho dinero del prestamo"
            )
            assert "¿Confirmo" in r2.text
            first = await cap.handle_followup("s1", "sí")
            assert "sensible" in first.text  # pide segundo sí
            second = await cap.handle_followup("s1", "confirmo")
            assert second.text == "Listo, lo corregí."
        finally:
            await db.close()

    async def test_cancel_before_correcting(self, tmp_path: Path) -> None:
        db, svc, cap, clock = await make(tmp_path)
        try:
            mid = await save(svc, "sx", "Leo cumple el 15", MemoryClass.PERSON)
            await intent(cap, "s1", "corrige lo de Leo")
            r = await cap.handle_followup("s1", "cancela")
            assert "lo dejo así" in r.text
            assert (await svc._view(mid)).content == "Leo cumple el 15"
        finally:
            await db.close()

    async def test_credential_rejected_in_new_content(
        self, tmp_path: Path
    ) -> None:
        db, svc, cap, clock = await make(tmp_path)
        try:
            await save(svc, "sx", "Leo cumple el 15", MemoryClass.PERSON)
            await intent(cap, "s1", "corrige lo de Leo")
            r = await cap.handle_followup("s1", "su clave es sk-abcdef12345678")
            assert "credencial" in r.text
            # La selección sigue viva para otro intento.
            assert await svc.get_selection("s1") is not None
        finally:
            await db.close()

    async def test_target_changed_before_content(self, tmp_path: Path) -> None:
        db, svc, cap, clock = await make(tmp_path)
        try:
            mid = await save(svc, "sx", "Leo cumple el 15", MemoryClass.PERSON)
            await intent(cap, "s1", "corrige lo de Leo")
            # El target cambia de versión antes de dar el contenido.
            await MemoriesRepo(db).transition(
                "max", mid, 1, updates={"updated_at": clock()}
            )
            r = await cap.handle_followup("s1", "Leo cumple el 16")
            assert "cambió" in r.text or "no existe" in r.text
        finally:
            await db.close()


class TestForgetAndShowSelection:
    async def test_forget_with_confirm_and_cutoff(self, tmp_path: Path) -> None:
        from asuna.storage.repos.context_cutoff import ContextCutoffRepo

        db, svc, cap, clock = await make(tmp_path)
        try:
            mid = await save(svc, "sx", "correr temprano", MemoryClass.ROUTINE)
            await intent(cap, "s1", "olvida lo de correr")
            done = await cap.handle_followup("s1", "sí")
            assert done.text == "Listo, lo olvidé."
            assert await MemoriesRepo(db).get("max", mid) is None
            assert await ContextCutoffRepo(db).get("max") == NOW
        finally:
            await db.close()

    async def test_show_sensitive_requires_confirm(self, tmp_path: Path) -> None:
        db, svc, cap, clock = await make(tmp_path)
        try:
            await save(svc, "sx", "vivo en la calle Reforma 100",
                       MemoryClass.PRACTICAL_FACT)  # private
            r = await intent(cap, "s1", "muéstrame lo de Reforma")
            assert "sensible" in r.text  # no lo mostró aún
            shown = await cap.handle_followup("s1", "sí")
            assert "Reforma" in shown.text
        finally:
            await db.close()

    async def test_show_everyday_direct(self, tmp_path: Path) -> None:
        db, svc, cap, clock = await make(tmp_path)
        try:
            await save(svc, "sx", "me gusta el jazz suave", MemoryClass.PREFERENCE)
            r = await intent(cap, "s1", "muéstrame lo de jazz")
            assert "jazz" in r.text  # everyday: directo
        finally:
            await db.close()


class TestPrivacy:
    async def test_no_content_in_selection_tables(self, tmp_path: Path) -> None:
        db, svc, cap, clock = await make(tmp_path)
        try:
            await save(svc, "sx", f"{TRAP} uno", MemoryClass.PREFERENCE)
            await save(svc, "sy", f"{TRAP} dos", MemoryClass.PRACTICAL_FACT)
            await intent(cap, "s1", f"olvida lo de {TRAP}")
            for row in await db.fetch_all("SELECT * FROM memory_selections"):
                for k in row.keys():
                    assert TRAP not in str(row[k])
        finally:
            await db.close()
