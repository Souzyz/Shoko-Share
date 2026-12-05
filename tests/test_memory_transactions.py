"""Commit 2 — fronteras transaccionales, reservas con token, idempotencia y
exclusiones.

- Un fallo inyectado en cualquier paso de confirm/reject/correct/cancel/forget
  revierte TODO (o no deja rastro): nada de estados intermedios.
- Confirmar de nuevo devuelve la MISMA evidencia, sin segunda mutación.
- Carrera ABA: liberar una reserva vieja por token no borra una nueva.
- Release concurrente deja el estado correcto.
- Rechazar lo mismo tras expirar la exclusión renueva los 90 días (UPSERT).
- Cancelar (propuesta o selección) libera la reserva sin estados intermedios.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import asuna.storage.repos.memories as memories_mod
from asuna.core.memory.models import (
    MemoryCandidate,
    MemoryClass,
    NoPendingProposalError,
    ProvenanceKind,
    Sensitivity,
)
from asuna.core.memory.service import MemoryService
from asuna.security.crypto import FieldCrypto
from asuna.security.keyed_digest import KeyedDigest
from asuna.security.secrets import generate_master_key
from asuna.storage.db import Database
from asuna.storage.migrations_runner import apply_migrations
from asuna.storage.repos.memories import MemoriesRepo
from asuna.storage.repos.memory_confirm_ledger import (
    MEMORY_KINDS,
    MemoryConfirmLedgerRepo,
)
from asuna.storage.repos.memory_exclusions import MemoryExclusionsRepo
from asuna.storage.repos.memory_selections import MemorySelectionsRepo
from asuna.storage.repos.proposal_reservations import ProposalReservationsRepo

NOW = datetime(2026, 7, 22, 16, 0, 0, tzinfo=timezone.utc)
KEY = generate_master_key().encode("ascii")


class Clock:
    def __init__(self, m: datetime) -> None:
        self.m = m

    def __call__(self) -> datetime:
        return self.m

    def advance(self, **k: int) -> None:
        self.m = self.m + timedelta(**k)


async def make_db(tmp_path: Path) -> Database:
    db = Database(tmp_path / "asuna.db")
    await apply_migrations(db)
    return db


def mem_service(db: Database, clock: Clock) -> MemoryService:
    return MemoryService(
        MemoriesRepo(db), MemoryExclusionsRepo(db),
        ProposalReservationsRepo(db), FieldCrypto(KEY), KeyedDigest(KEY),
        owner_id="max", selections=MemorySelectionsRepo(db), clock=clock,
    )


def _cand(content: str, cls=MemoryClass.PREFERENCE) -> MemoryCandidate:
    return MemoryCandidate(
        content=content, memory_class=cls,
        provenance_kind=ProvenanceKind.EXPLICIT_REQUEST,
    )


async def _save(svc: MemoryService, session: str, content: str) -> str:
    await svc.propose(session, _cand(content))
    r = await svc.confirm(session)
    if r.kind == "reinforced_needed":
        r = await svc.confirm(session)
    return r.view.id


class Boom(RuntimeError):
    pass


def _raise(*_a, **_k):  # noqa: ANN002, ANN003
    raise Boom("fallo inyectado")


class TestAtomicRollback:
    async def test_confirm_failure_leaves_proposal_confirmable(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db = await make_db(tmp_path)
        try:
            svc = mem_service(db, Clock(NOW))
            await svc.propose("s1", _cand("me gusta el te verde"))
            # Falla el último paso (ledger) DENTRO de la transacción de activar.
            monkeypatch.setattr(
                memories_mod, "upsert_confirm_ledger_on_conn", _raise
            )
            with pytest.raises(Boom):
                await svc.confirm("s1")
            monkeypatch.undo()
            # Nada activo, la propuesta sigue viva y se confirma al reintentar.
            assert await MemoriesRepo(db).list_active("max") == []
            assert await svc.pending_outcome("s1") is not None
            r = await svc.confirm("s1")
            assert r.kind == "activated"
            assert len(await MemoriesRepo(db).list_active("max")) == 1
        finally:
            await db.close()

    async def test_reject_failure_keeps_proposal_and_no_exclusion(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db = await make_db(tmp_path)
        try:
            svc = mem_service(db, Clock(NOW))
            await svc.propose("s1", _cand("no guardes esto"))
            monkeypatch.setattr(
                memories_mod, "upsert_exclusion_on_conn", _raise
            )
            with pytest.raises(Boom):
                await svc.reject("s1")
            monkeypatch.undo()
            # La propuesta sigue confirmable y NO quedó ninguna exclusión.
            assert await svc.pending_outcome("s1") is not None
            assert await MemoryExclusionsRepo(db).list_meta("max") == []
        finally:
            await db.close()

    async def test_correct_failure_leaves_target_unchanged(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db = await make_db(tmp_path)
        try:
            svc = mem_service(db, Clock(NOW))
            mid = await _save(svc, "s1", "Leo cumple el 15 de marzo")
            await svc.propose_correction("s2", mid, "Leo cumple el 16 de marzo")
            monkeypatch.setattr(
                memories_mod, "upsert_confirm_ledger_on_conn", _raise
            )
            with pytest.raises(Boom):
                await svc.confirm("s2")
            monkeypatch.undo()
            # El target conserva el contenido viejo; la propuesta sigue viva.
            view = await svc._view(mid)
            assert "15 de marzo" in view.content
            assert await svc.pending_outcome("s2") is not None
        finally:
            await db.close()

    async def test_cancel_failure_keeps_proposal(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db = await make_db(tmp_path)
        try:
            svc = mem_service(db, Clock(NOW))
            await svc.propose("s1", _cand("algo cancelable"))
            monkeypatch.setattr(
                memories_mod, "release_reservation_on_conn", _raise
            )
            with pytest.raises(Boom):
                await svc.cancel("s1")
            monkeypatch.undo()
            assert await svc.pending_outcome("s1") is not None
        finally:
            await db.close()

    async def test_forget_failure_keeps_memory_active(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db = await make_db(tmp_path)
        try:
            svc = mem_service(db, Clock(NOW))
            mid = await _save(svc, "s1", "algo para olvidar")
            monkeypatch.setattr(memories_mod, "advance_cutoff_on_conn", _raise)
            with pytest.raises(Boom):
                await svc.forget_by_id(mid)
            monkeypatch.undo()
            # El recuerdo sigue activo y no se escribió auditoría.
            assert len(await MemoriesRepo(db).list_active("max")) == 1
            assert await db.fetch_all("SELECT * FROM memory_forget_audit") == []
        finally:
            await db.close()


class TestIdempotentConfirm:
    async def test_repeated_confirm_same_evidence_no_duplicate(
        self, tmp_path: Path
    ) -> None:
        db = await make_db(tmp_path)
        try:
            svc = mem_service(db, Clock(NOW))
            await svc.propose("s1", _cand("me gusta el jazz"))
            first = await svc.confirm("s1")
            second = await svc.confirm("s1")
            # Misma evidencia exacta, y NO se creó un segundo recuerdo.
            assert second.kind == "activated"
            assert second.evidence == first.evidence
            assert len(await MemoriesRepo(db).list_active("max")) == 1
        finally:
            await db.close()

    async def test_repeated_correct_confirm_same_evidence(
        self, tmp_path: Path
    ) -> None:
        db = await make_db(tmp_path)
        try:
            svc = mem_service(db, Clock(NOW))
            mid = await _save(svc, "s1", "Ana llega a las 5")
            await svc.propose_correction("s2", mid, "Ana llega a las 6")
            first = await svc.confirm("s2")
            second = await svc.confirm("s2")
            assert first.evidence.action_kind.value == "memory_corrected"
            assert second.evidence == first.evidence
            view = await svc._view(mid)
            assert "las 6" in view.content
        finally:
            await db.close()

    async def test_expired_ledger_window_stops_replay(
        self, tmp_path: Path
    ) -> None:
        db = await make_db(tmp_path)
        try:
            clock = Clock(NOW)
            svc = mem_service(db, clock)
            await svc.propose("s1", _cand("café doble"))
            await svc.confirm("s1")
            # Pasada la ventana de idempotencia (TTL), repetir "sí" es honesto.
            clock.advance(minutes=30)
            with pytest.raises(NoPendingProposalError):
                await svc.confirm("s1")
        finally:
            await db.close()


class TestReservationToken:
    async def test_stale_release_does_not_clobber_new_reservation(
        self, tmp_path: Path
    ) -> None:
        db = await make_db(tmp_path)
        try:
            res = ProposalReservationsRepo(db)
            noop = lambda conn: None  # noqa: E731
            # R1 (memoria, token A) → liberada correctamente por su token.
            await res.reserve("max", "s", "memory", "A", NOW, NOW + timedelta(minutes=10), noop)
            await res.release("max", "s", "A")
            # R2 (recordatorio, token B) toma la misma sesión.
            await res.reserve("max", "s", "reminder", "B", NOW, NOW + timedelta(minutes=10), noop)
            # Liberación TARDÍA del token viejo A: no debe tocar R2.
            await res.release("max", "s", "A")
            assert await res.active_domain("max", "s", NOW) == "reminder"
        finally:
            await db.close()

    async def test_concurrent_release_leaves_correct_state(
        self, tmp_path: Path
    ) -> None:
        db = await make_db(tmp_path)
        try:
            res = ProposalReservationsRepo(db)
            noop = lambda conn: None  # noqa: E731
            await res.reserve("max", "s", "reminder", "B", NOW, NOW + timedelta(minutes=10), noop)
            # Dos liberaciones a la vez: token viejo A (no-op) y token real B.
            await asyncio.gather(
                res.release("max", "s", "A"),
                res.release("max", "s", "B"),
            )
            assert await res.active_domain("max", "s", NOW) is None
        finally:
            await db.close()


class TestExclusionRenewal:
    async def test_reexpired_rejection_renews_ninety_days(
        self, tmp_path: Path
    ) -> None:
        db = await make_db(tmp_path)
        try:
            clock = Clock(NOW)
            svc = mem_service(db, clock)
            await svc.propose("s1", _cand("no me guardes la rutina X"))
            await svc.reject("s1")
            metas = await MemoryExclusionsRepo(db).list_meta("max")
            assert len(metas) == 1
            assert metas[0].expires_at == NOW + timedelta(days=90)
            # 91 días después: la exclusión venció; re-proponer el MISMO
            # contenido ahora es posible (ya no excluye) y volver a rechazarlo
            # RENUEVA la ventana de 90 días (UPSERT, no INSERT OR IGNORE).
            clock.advance(days=91)
            later = clock()
            await svc.propose("s2", _cand("no me guardes la rutina X"))
            await svc.reject("s2")
            metas2 = await MemoryExclusionsRepo(db).list_meta("max")
            assert len(metas2) == 1  # renovada, no duplicada
            assert metas2[0].expires_at == later + timedelta(days=90)
            assert metas2[0].rejected_at == later
        finally:
            await db.close()


class TestCancellationNoIntermediateState:
    async def test_cancel_proposal_frees_reservation(
        self, tmp_path: Path
    ) -> None:
        db = await make_db(tmp_path)
        try:
            svc = mem_service(db, Clock(NOW))
            res = ProposalReservationsRepo(db)
            await svc.propose("s1", _cand("algo temporal"))
            assert await res.active_domain("max", "s1", NOW) == "memory"
            await svc.cancel("s1")
            # Ni propuesta ni reserva: la sesión queda limpia para otra.
            assert await svc.pending_outcome("s1") is None
            assert await res.active_domain("max", "s1", NOW) is None
            # Y se puede proponer de nuevo (reserva libre).
            await svc.propose("s1", _cand("algo nuevo"))
            assert await svc.pending_outcome("s1") is not None
        finally:
            await db.close()

    async def test_cancel_selection_frees_reservation(
        self, tmp_path: Path
    ) -> None:
        db = await make_db(tmp_path)
        try:
            svc = mem_service(db, Clock(NOW))
            res = ProposalReservationsRepo(db)
            # Dos recuerdos con un término común → selección de 2 candidatos.
            await _save(svc, "a", "el proyecto Fenix va lento")
            await _save(svc, "b", "el proyecto Fenix cambia de rumbo")
            refs = await svc.resolve(
                "Fenix", allowed=(Sensitivity.EVERYDAY, Sensitivity.PERSONAL)
            )
            assert len(refs) >= 2
            assert await svc.create_selection(
                "s1", "correct", refs, stage="awaiting_choice"
            )
            assert await res.active_domain("max", "s1", NOW) == "memory"
            await svc.cancel_selection("s1")
            assert await svc.get_selection("s1") is None
            assert await res.active_domain("max", "s1", NOW) is None
        finally:
            await db.close()

    async def test_ledger_present_after_action_evidence_never_lost(
        self, tmp_path: Path
    ) -> None:
        # Tras una acción consumada, la evidencia es reconstruible (ledger).
        db = await make_db(tmp_path)
        try:
            svc = mem_service(db, Clock(NOW))
            await svc.propose("s1", _cand("dato con evidencia"))
            await svc.confirm("s1")
            row = await MemoryConfirmLedgerRepo(db).get_active(
            "max", "s1", NOW, kinds=MEMORY_KINDS)
            assert row is not None and row.action_kind == "memory_saved"
        finally:
            await db.close()
