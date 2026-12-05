"""Microfixes 1 y 2: una sola propuesta activa por sesión garantizada
atómicamente, y aislamiento de session_id en las consultas LIKE."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from asuna.core.reminders.service import (
    PendingProposalExistsError,
    ReminderService,
)
from asuna.security.crypto import FieldCrypto
from asuna.security.secrets import generate_master_key
from asuna.storage.db import Database
from asuna.storage.migrations_runner import apply_migrations
from asuna.storage.repos.pending_actions import PendingActionsRepo
from asuna.storage.repos.reminders import RemindersRepo

START = datetime(2026, 7, 22, 16, 0, 0, tzinfo=timezone.utc)
KEY = generate_master_key().encode("ascii")
TRAP = "SECRETO-DE-OTRA-SESION"


class Clock:
    def __init__(self, moment: datetime) -> None:
        self.moment = moment

    def __call__(self) -> datetime:
        return self.moment

    def advance(self, **kwargs: int) -> None:
        self.moment = self.moment + timedelta(**kwargs)


def service_for(db: Database, clock: Clock) -> ReminderService:
    return ReminderService(
        RemindersRepo(db),
        PendingActionsRepo(db),
        FieldCrypto(KEY),
        timezone_name="America/Mexico_City",
        ttl_minutes=10,
        clock=clock,
    )


async def count_pending(db: Database, now: datetime | None = None) -> int:
    """Filas pending. Con `now`, solo las VIGENTES (una expirada conserva
    status='pending' hasta la limpieza, pero no cuenta como activa)."""
    if now is None:
        rows = await db.fetch_all(
            "SELECT COUNT(*) AS n FROM pending_actions WHERE status = 'pending'"
        )
    else:
        from asuna.storage.timefmt import to_utc_iso

        rows = await db.fetch_all(
            "SELECT COUNT(*) AS n FROM pending_actions"
            " WHERE status = 'pending' AND expires_at > ?",
            (to_utc_iso(now),),
        )
    return rows[0]["n"]


class TestAtomicSingleProposal:
    async def test_two_concurrent_proposes_same_service(
        self, tmp_path: Path
    ) -> None:
        db = Database(tmp_path / "asuna.db")
        await apply_migrations(db)
        service = service_for(db, Clock(START))
        try:
            results = await asyncio.gather(
                service.propose("s1", "algo mañana a las 9 am"),
                service.propose("s1", "otra cosa mañana a las 3 pm"),
                return_exceptions=True,
            )
            oks = [r for r in results if not isinstance(r, Exception)]
            errs = [r for r in results if isinstance(r, Exception)]
            assert len(oks) == 1  # exactamente una tuvo éxito
            assert len(errs) == 1
            assert isinstance(errs[0], PendingProposalExistsError)
            assert await count_pending(db) == 1  # una sola fila
        finally:
            await db.close()

    async def test_two_databases_same_file_one_winner(
        self, tmp_path: Path
    ) -> None:
        path = tmp_path / "asuna.db"
        setup = Database(path)
        await apply_migrations(setup)
        await setup.close()
        db_a = Database(path)
        db_b = Database(path)
        clock = Clock(START)
        try:
            results = await asyncio.gather(
                service_for(db_a, clock).propose(
                    "s1", "A mañana a las 9 am"
                ),
                service_for(db_b, clock).propose(
                    "s1", "B mañana a las 3 pm"
                ),
                return_exceptions=True,
            )
            oks = [r for r in results if not isinstance(r, Exception)]
            assert len(oks) == 1  # BEGIN IMMEDIATE serializa entre conexiones
            assert await count_pending(db_a) == 1
        finally:
            await db_a.close()
            await db_b.close()

    async def test_distinct_sessions_propose_in_parallel(
        self, tmp_path: Path
    ) -> None:
        db = Database(tmp_path / "asuna.db")
        await apply_migrations(db)
        service = service_for(db, Clock(START))
        try:
            results = await asyncio.gather(
                service.propose("s1", "A mañana a las 9 am"),
                service.propose("s2", "B mañana a las 3 pm"),
                service.propose("s3", "C mañana a las 5 pm"),
            )
            assert all(r.stage == "preview" for r in results)
            assert await count_pending(db) == 3
        finally:
            await db.close()

    async def test_new_proposal_after_cancel_or_expire(
        self, tmp_path: Path
    ) -> None:
        db = Database(tmp_path / "asuna.db")
        await apply_migrations(db)
        clock = Clock(START)
        service = service_for(db, clock)
        try:
            await service.propose("s1", "A mañana a las 9 am")
            # Cancelar libera la sesión.
            await service.reject("s1")
            await service.propose("s1", "B mañana a las 3 pm")
            assert await count_pending(db) == 1
            # Expirar también libera.
            clock.advance(minutes=11)
            again = await service.propose("s1", "C mañana a las 5 pm")
            assert again.stage == "preview"
            # Solo una VIGENTE (la expirada ya no cuenta como activa).
            assert await count_pending(db, now=clock()) == 1
        finally:
            await db.close()

    async def test_confirm_never_sees_two(self, tmp_path: Path) -> None:
        db = Database(tmp_path / "asuna.db")
        await apply_migrations(db)
        service = service_for(db, Clock(START))
        try:
            await asyncio.gather(
                service.propose("s1", "A mañana a las 9 am"),
                service.propose("s1", "B mañana a las 3 pm"),
                return_exceptions=True,
            )
            # La API corregida garantiza una sola: confirmar no es ambiguo.
            view, evidence = await service.confirm("s1")
            assert evidence.status == "ok"
            assert view.content in ("A", "B")
        finally:
            await db.close()


class TestSessionIdLikeIsolation:
    @pytest.mark.parametrize("victim", ["x", "clia", "cli-b", "otra"])
    @pytest.mark.parametrize("attacker", ["%", "cli-%", "cli_", "cli-\\", "_"])
    async def test_wildcard_session_cannot_reach_others(
        self, tmp_path: Path, victim: str, attacker: str
    ) -> None:
        db = Database(tmp_path / "asuna.db")
        await apply_migrations(db)
        service = service_for(db, Clock(START))
        try:
            # La víctima crea una propuesta real con contenido sensible.
            await service.propose(victim, f"{TRAP} mañana a las 9 am")
            # Una sesión con comodines LIKE no puede verla ni tocarla.
            pending = await service.pending_outcome(attacker)
            assert pending is None
            from asuna.core.reminders.service import NoPendingProposalError

            with pytest.raises(NoPendingProposalError) as excinfo:
                await service.confirm(attacker)
            with pytest.raises(NoPendingProposalError):
                await service.answer(attacker, "a las 8")
            assert TRAP not in str(excinfo.value) + repr(excinfo.value)
            # Y el atacante puede proponer lo suyo sin colisionar.
            own = await service.propose(attacker, "propia mañana a las 2 pm")
            assert own.stage == "preview"
        finally:
            await db.close()

    async def test_similar_prefixes_are_independent(
        self, tmp_path: Path
    ) -> None:
        # "cli_" (underscore literal) vs "clix": sin escape, "_" casaría con
        # cualquier carácter; con escape, son sesiones distintas.
        db = Database(tmp_path / "asuna.db")
        await apply_migrations(db)
        service = service_for(db, Clock(START))
        try:
            await service.propose("clix", f"{TRAP} mañana a las 9 am")
            # "cli_" no debe ver la propuesta de "clix".
            assert await service.pending_outcome("cli_") is None
            # y "cli_" puede tener la suya.
            await service.propose("cli_", "mía mañana a las 4 pm")
            assert await count_pending(db) == 2
        finally:
            await db.close()
