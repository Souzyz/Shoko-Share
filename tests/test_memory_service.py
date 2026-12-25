"""Pruebas de MemoryService: propuesta, confirmación normal y reforzada,
corrección, rechazo/exclusión, credenciales, cifrado, aislamiento de owners."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from asuna.core.memory.models import (
    CredentialInMemoryError,
    DuplicateMemoryError,
    ExcludedMemoryError,
    MemoryCandidate,
    MemoryClass,
    MemoryConflictError,
    MemoryError,
    NoPendingProposalError,
    PendingProposalExistsError,
    ProposalRateLimitedError,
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
from asuna.storage.repos.memory_exclusions import MemoryExclusionsRepo
from asuna.storage.repos.proposal_reservations import ProposalReservationsRepo

NOW = datetime(2026, 7, 22, 16, 0, 0, tzinfo=timezone.utc)
KEY = generate_master_key().encode("ascii")
TRAP = "SECRETO-TRAMPA-MEMORIA"


class Clock:
    def __init__(self, moment: datetime) -> None:
        self.moment = moment

    def __call__(self) -> datetime:
        return self.moment

    def advance(self, **kwargs: int) -> None:
        self.moment = self.moment + timedelta(**kwargs)


def service_for(db: Database, clock: Clock, owner: str = "max") -> MemoryService:
    return MemoryService(
        MemoriesRepo(db),
        MemoryExclusionsRepo(db),
        ProposalReservationsRepo(db),
        FieldCrypto(KEY),
        KeyedDigest(KEY),
        owner_id=owner,
        proposal_ttl_minutes=10,
        exclusion_days=90,
        max_proposals_per_hour=2,
        clock=clock,
    )


def candidate(
    content: str = "café sin azúcar",
    class_: MemoryClass = MemoryClass.PREFERENCE,
    provenance: ProvenanceKind = ProvenanceKind.EXPLICIT_REQUEST,
) -> MemoryCandidate:
    return MemoryCandidate(
        content=content, memory_class=class_, provenance_kind=provenance
    )


def suggested(content: str) -> MemoryCandidate:
    return candidate(content, provenance=ProvenanceKind.LLM_SUGGESTED)


async def make_db(tmp_path: Path, name: str = "asuna.db") -> Database:
    db = Database(tmp_path / name)
    await apply_migrations(db)
    return db


class TestNormalFlow:
    async def test_propose_confirm_activates(self, tmp_path: Path) -> None:
        db = await make_db(tmp_path)
        try:
            svc = service_for(db, Clock(NOW))
            outcome = await svc.propose("s1", candidate())
            assert outcome.stage == "preview"
            assert outcome.reinforced is False
            assert "«café sin azúcar»" in "\n".join(outcome.preview_lines)
            result = await svc.confirm("s1")
            assert result.kind == "activated"
            assert result.view.content == "café sin azúcar"
            assert result.evidence.action_kind.value == "memory_saved"
            # Recuperable como activo.
            actives = await MemoriesRepo(db).list_active("max")
            assert len(actives) == 1 and actives[0].status == "active"
        finally:
            await db.close()

    async def test_no_confirmation_no_active(self, tmp_path: Path) -> None:
        db = await make_db(tmp_path)
        try:
            svc = service_for(db, Clock(NOW))
            await svc.propose("s1", candidate())
            # Sin confirmar: nada activo.
            assert await MemoriesRepo(db).list_active("max") == []
        finally:
            await db.close()

    async def test_one_pending_per_session(self, tmp_path: Path) -> None:
        db = await make_db(tmp_path)
        try:
            svc = service_for(db, Clock(NOW))
            await svc.propose("s1", candidate())
            with pytest.raises(PendingProposalExistsError):
                await svc.propose("s1", candidate("otra cosa"))
        finally:
            await db.close()


class TestReinforced:
    async def _propose_sensitive(self, svc: MemoryService, session="s1"):
        return await svc.propose(
            session,
            candidate(
                "mi meta de ahorro es 50 mil",
                class_=MemoryClass.PROJECT,
            ),
        )

    async def test_normal_confirm_never_activates_sensitive(
        self, tmp_path: Path
    ) -> None:
        db = await make_db(tmp_path)
        try:
            svc = service_for(db, Clock(NOW))
            outcome = await self._propose_sensitive(svc)
            assert outcome.reinforced is True
            # Primer "confirmo" NO activa: solo avanza a etapa reforzada.
            first = await svc.confirm("s1")
            assert first.kind == "reinforced_needed"
            assert first.outcome.stage == "reinforced_preview"
            assert await MemoriesRepo(db).list_active("max") == []
            # Segundo "confirmo" sí activa, con review_due_at.
            second = await svc.confirm("s1")
            assert second.kind == "activated"
            stored = (await MemoriesRepo(db).list_active("max"))[0]
            assert stored.sensitivity == "highly_sensitive"
            assert stored.review_due_at is not None
        finally:
            await db.close()

    async def test_reinforced_concurrent_first_confirm(
        self, tmp_path: Path
    ) -> None:
        db = await make_db(tmp_path)
        try:
            svc = service_for(db, Clock(NOW))
            await self._propose_sensitive(svc)
            # Dos primeros "confirmo" concurrentes: uno avanza, el otro ve
            # la versión cambiada (jamás activa por accidente).
            results = await asyncio.gather(
                svc.confirm("s1"), svc.confirm("s1"),
                return_exceptions=True,
            )
            kinds = [
                r.kind for r in results if not isinstance(r, Exception)
            ]
            errs = [r for r in results if isinstance(r, Exception)]
            assert kinds.count("reinforced_needed") >= 1
            assert all(isinstance(e, MemoryConflictError) for e in errs)
            assert await MemoriesRepo(db).list_active("max") == []
        finally:
            await db.close()


class TestRejectExclusion:
    async def test_reject_excludes_for_90_days(self, tmp_path: Path) -> None:
        db = await make_db(tmp_path)
        try:
            clock = Clock(NOW)
            svc = service_for(db, clock)
            await svc.propose("s1", candidate())
            await svc.reject("s1")
            # Reproponer lo mismo dentro de 90 días → excluido.
            with pytest.raises(ExcludedMemoryError):
                await svc.propose("s1", candidate())
            # A los 91 días ya no.
            clock.advance(days=91)
            outcome = await svc.propose("s1", candidate())
            assert outcome.stage == "preview"
            # La exclusión no guarda el contenido.
            for row in await db.fetch_all("SELECT * FROM memory_exclusions"):
                for key in row.keys():
                    assert "café" not in str(row[key])
        finally:
            await db.close()


class TestCorrection:
    async def _seed_active(self, svc: MemoryService) -> str:
        await svc.propose(
            "s1", candidate("Leo cumple el 15", class_=MemoryClass.PERSON)
        )
        result = await svc.confirm("s1")
        return result.view.id

    async def test_correction_replaces_in_place(self, tmp_path: Path) -> None:
        db = await make_db(tmp_path)
        try:
            svc = service_for(db, Clock(NOW))
            target = await self._seed_active(svc)
            await svc.propose_correction("s2", target, "Leo cumple el 16")
            result = await svc.confirm("s2")
            assert result.kind == "activated"
            assert result.evidence.action_kind.value == "memory_corrected"
            view = await svc._view(target)
            assert view.content == "Leo cumple el 16"
            # Sigue habiendo UN solo activo (reemplazo en sitio).
            assert len(await MemoriesRepo(db).list_active("max")) == 1
        finally:
            await db.close()

    async def test_correction_target_deleted(self, tmp_path: Path) -> None:
        db = await make_db(tmp_path)
        try:
            svc = service_for(db, Clock(NOW))
            target = await self._seed_active(svc)
            await svc.propose_correction("s2", target, "Leo cumple el 16")
            # El target se borra antes de confirmar.
            await MemoriesRepo(db).transition(
                "max", target, 1,
                updates={"status": "active"},  # bump version to break precond?
            )
            # Simular borrado físico del target.
            await db.execute("DELETE FROM memories WHERE id = ?", (target,))
            with pytest.raises(MemoryError):
                await svc.confirm("s2")
        finally:
            await db.close()

    async def test_correction_target_changed(self, tmp_path: Path) -> None:
        db = await make_db(tmp_path)
        try:
            svc = service_for(db, Clock(NOW))
            target = await self._seed_active(svc)
            await svc.propose_correction("s2", target, "Leo cumple el 16")
            # El target cambia (otra corrección aplicada) → version mismatch.
            await MemoriesRepo(db).transition(
                "max", target, 1, updates={"updated_at": NOW}
            )
            with pytest.raises(MemoryConflictError):
                await svc.confirm("s2")
        finally:
            await db.close()


class TestGuards:
    async def test_credential_rejected(self, tmp_path: Path) -> None:
        db = await make_db(tmp_path)
        try:
            svc = service_for(db, Clock(NOW))
            with pytest.raises(CredentialInMemoryError):
                await svc.propose(
                    "s1", candidate("mi llave es sk-abcdef12345678zz")
                )
            # No dejó rastro en tablas.
            assert await MemoriesRepo(db).list_active("max") == []
            assert await db.fetch_all("SELECT * FROM memories") == []
        finally:
            await db.close()

    async def test_llm_cannot_suggest_sensitive(self, tmp_path: Path) -> None:
        db = await make_db(tmp_path)
        try:
            svc = service_for(db, Clock(NOW))
            with pytest.raises(MemoryError):
                await svc.propose(
                    "s1",
                    candidate(
                        "mi meta de ahorro es 50 mil",
                        class_=MemoryClass.PROJECT,
                        provenance=ProvenanceKind.LLM_SUGGESTED,
                    ),
                )
        finally:
            await db.close()

    async def test_duplicate_active_rejected(self, tmp_path: Path) -> None:
        db = await make_db(tmp_path)
        try:
            svc = service_for(db, Clock(NOW))
            await svc.propose("s1", candidate())
            await svc.confirm("s1")
            with pytest.raises(DuplicateMemoryError):
                await svc.propose("s2", candidate())
        finally:
            await db.close()

    async def test_rate_limit_two_per_hour(self, tmp_path: Path) -> None:
        db = await make_db(tmp_path)
        try:
            clock = Clock(NOW)
            svc = service_for(db, clock)
            await svc.propose("s1", suggested("me gusta el jazz"))
            await svc.cancel("s1")
            await svc.propose("s2", suggested("me gusta el té"))
            await svc.cancel("s2")
            # Tercera en la misma hora → bloqueada.
            with pytest.raises(ProposalRateLimitedError):
                await svc.propose("s3", suggested("me gusta el pan"))
            # Lo que pide el usuario no: ni la obedece ni la gasta.
            for n in range(4):
                assert (await svc.propose("s3", candidate(f"dato {n}"))).stage == "preview"
                await svc.cancel("s3")
            # Pasada la hora, de nuevo permitido.
            clock.advance(hours=1, minutes=1)
            assert (await svc.propose("s4", suggested("me gusta el pan"))).stage == "preview"
        finally:
            await db.close()


class TestPrivacyAndIsolation:
    async def test_content_absent_from_tables(self, tmp_path: Path) -> None:
        db = await make_db(tmp_path)
        try:
            svc = service_for(db, Clock(NOW))
            await svc.propose("s1", candidate(f"{TRAP} y más"))
            await svc.confirm("s1")
            for table in ("memories", "memory_terms", "proposal_reservations"):
                for row in await db.fetch_all(f"SELECT * FROM {table}"):
                    for key in row.keys():
                        assert TRAP not in str(row[key])
        finally:
            await db.close()

    async def test_two_owners_isolated(self, tmp_path: Path) -> None:
        db = await make_db(tmp_path)
        try:
            max_svc = service_for(db, Clock(NOW), owner="max")
            ana_svc = service_for(db, Clock(NOW), owner="ana")
            await max_svc.propose("s1", candidate("secreto de max"))
            await max_svc.confirm("s1")
            # ana no ve nada de max.
            assert await MemoriesRepo(db).list_active("ana") == []
            assert await ana_svc.pending_outcome("s1") is None
        finally:
            await db.close()

    async def test_view_repr_hides_content(self, tmp_path: Path) -> None:
        db = await make_db(tmp_path)
        try:
            svc = service_for(db, Clock(NOW))
            await svc.propose("s1", candidate(f"{TRAP} secreto"))
            result = await svc.confirm("s1")
            assert TRAP in result.view.content
            assert TRAP not in repr(result.view) + str(result.view)
        finally:
            await db.close()
