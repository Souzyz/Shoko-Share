"""C8.1: corrección versionada (`propose_correction_if_version`) y divulgación
mínima (`summaries(label_sensitivities=...)`).

- La trampa criptográfica demuestra que el perfil Desktop NO abre el sobre de
  personal/private/highly_sensitive; el default sigue abriendo personal.
- La barrera transaccional valida target activo + versión EXACTA dentro del
  BEGIN IMMEDIATE de la reserva, ANTES del rate-limit: gone/stale jamás se
  disfrazan de rate-limited; toda excepción revierte reserva/propuesta/evento.
- Un target que cambia después de proponer no puede sobrescribirse al
  confirmar (WHERE versionado de apply_correction, ya existente).
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest

from asuna.core.memory.models import (
    MemoryClass,
    MemoryConflictError,
    MemoryEnvelope,
    MemoryNotFoundError,
    ProposalRateLimitedError,
    ProvenanceKind,
    Sensitivity,
)
from asuna.storage.db import Database, transaction
from asuna.storage.repos.memories import (
    MemoryRow,
    active_version_on_conn,
    insert_proposal_on_conn,
)
from asuna.storage.repos.proposal_shown_events import insert_shown_event
from test_memory_service import NOW, Clock, make_db, service_for

DESKTOP_LABELS = frozenset({Sensitivity.EVERYDAY})


async def make_active(
    svc, db: Database, content: str, sensitivity: Sensitivity,
    class_: MemoryClass = MemoryClass.PRACTICAL_FACT,
    category: str = "cotidiano",
    review_due_at: datetime | None = None,
) -> str:
    """Inserta un recuerdo ACTIVO con la sensibilidad deseada (white-box de
    pruebas: el sobre se sella coherente con la fila para que `_open` valide)."""
    memory_id = uuid.uuid4().hex
    envelope = MemoryEnvelope(
        memory_id=memory_id, owner_id="max", memory_class=class_,
        sensitivity=sensitivity,
        provenance_kind=ProvenanceKind.EXPLICIT_REQUEST,
        provenance_at="2026-07-22", content=content,
    )
    row = MemoryRow(
        id=memory_id, owner_id="max", status="active",
        **{"class": class_.value}, sensitivity=sensitivity.value,
        content_ciphertext=svc._envelope.seal(envelope),
        canonical_hmac=svc._canonical_hmac(class_, content),
        category_general=category,
        created_at=NOW, updated_at=NOW, review_due_at=review_due_at,
        idempotency_key=f"mem:max:{memory_id}",
    )

    def work(conn) -> None:  # noqa: ANN001
        with transaction(conn):
            insert_proposal_on_conn(conn, row, ())

    await db.run(work)
    return memory_id


async def count(db: Database, sql: str) -> int:
    row = await db.fetch_one(f"SELECT COUNT(*) AS n FROM {sql}")
    return row["n"]


async def exhaust_rate_limit(db: Database, now: datetime) -> None:
    def work(conn) -> None:  # noqa: ANN001
        with transaction(conn):
            insert_shown_event(conn, "max", "otra-sesion-1", now)
            insert_shown_event(conn, "max", "otra-sesion-2", now)

    await db.run(work)


async def bump_version(db: Database, memory_id: str) -> None:
    def work(conn) -> None:  # noqa: ANN001
        with transaction(conn):
            conn.execute(
                "UPDATE memories SET row_version = row_version + 1"
                " WHERE id = ? AND owner_id = 'max'",
                (memory_id,),
            )

    await db.run(work)


class TestMinimalDisclosure:
    async def test_desktop_profile_never_opens_non_everyday(
        self, tmp_path: Path
    ) -> None:
        db = await make_db(tmp_path)
        try:
            svc = service_for(db, Clock(NOW))
            ids = {
                "everyday": await make_active(
                    svc, db, "café de olla sin azúcar", Sensitivity.EVERYDAY
                ),
                "personal": await make_active(
                    svc, db, "los martes juega fútbol", Sensitivity.PERSONAL
                ),
                "private": await make_active(
                    svc, db, "dato privado de prueba", Sensitivity.PRIVATE,
                    category="finanzas",
                ),
                "hs": await make_active(
                    svc, db, "dato muy sensible de prueba",
                    Sensitivity.HIGHLY_SENSITIVE, category="salud",
                ),
            }
            opened: list[str] = []
            original = svc._open
            svc._open = lambda row: (opened.append(row.id), original(row))[1]

            rows = await svc.summaries(label_sensitivities=DESKTOP_LABELS)
            # TRAMPA: solo el sobre everyday se abrió.
            assert opened == [ids["everyday"]]
            by_id = {r.id: r for r in rows}
            assert by_id[ids["everyday"]].label.startswith("café de olla")
            for key in ("personal", "private", "hs"):
                assert by_id[ids[key]].label == "(privado)"
                # Metadatos seguros SIEMPRE presentes.
                assert by_id[ids[key]].row_version == 0
                assert by_id[ids[key]].date
                assert by_id[ids[key]].sensitivity is not None

            # Default: conducta actual intacta (personal SÍ se abre).
            opened.clear()
            rows = await svc.summaries()
            assert ids["everyday"] in opened and ids["personal"] in opened
            assert ids["private"] not in opened and ids["hs"] not in opened
            by_id = {r.id: r for r in rows}
            assert by_id[ids["personal"]].label.startswith("los martes")
        finally:
            await db.close()


class TestVersionedCorrection:
    async def test_ok_creates_proposal_and_confirm_applies(
        self, tmp_path: Path
    ) -> None:
        db = await make_db(tmp_path)
        try:
            svc = service_for(db, Clock(NOW))
            target = await make_active(
                svc, db, "vive en la colonia Centro", Sensitivity.EVERYDAY
            )
            outcome = await svc.propose_correction_if_version(
                "memoria-ui", target, 0, "vive en la colonia Roma Norte"
            )
            assert outcome.stage == "preview"
            result = await svc.confirm("memoria-ui")
            assert result.kind == "activated"
            row = await svc._memories.get("max", target)
            assert svc._open(row).content == "vive en la colonia Roma Norte"
        finally:
            await db.close()

    async def test_stale_precheck_no_side_effects(self, tmp_path: Path) -> None:
        db = await make_db(tmp_path)
        try:
            svc = service_for(db, Clock(NOW))
            target = await make_active(
                svc, db, "contenido original x1", Sensitivity.EVERYDAY
            )
            with pytest.raises(MemoryConflictError):
                await svc.propose_correction_if_version(
                    "memoria-ui", target, 7, "otro contenido"  # versión vieja
                )
            assert await count(db, "proposal_reservations") == 0
            assert await count(db, "memories WHERE status='proposed'") == 0
            assert await count(db, "proposal_shown_events") == 0
        finally:
            await db.close()

    async def test_gone_precheck(self, tmp_path: Path) -> None:
        db = await make_db(tmp_path)
        try:
            svc = service_for(db, Clock(NOW))
            with pytest.raises(MemoryNotFoundError):
                await svc.propose_correction_if_version(
                    "memoria-ui", "no-existe", 0, "algo"
                )
        finally:
            await db.close()

    async def test_race_stale_inside_txn_beats_rate_limit(
        self, tmp_path: Path
    ) -> None:
        """El target cambia ENTRE el precheck y la transacción, con el
        rate-limit YA AGOTADO: el desenlace es stale (no rate-limited) y no
        queda reserva, propuesta ni evento."""
        db = await make_db(tmp_path)
        try:
            svc = service_for(db, Clock(NOW))
            target = await make_active(
                svc, db, "contenido original x2", Sensitivity.EVERYDAY
            )
            await exhaust_rate_limit(db, NOW)
            shown_before = await count(db, "proposal_shown_events")
            original_reserve = svc._reservations.reserve

            async def racing_reserve(*args, **kwargs):  # noqa: ANN002, ANN003
                await bump_version(db, target)  # la carrera gana aquí
                return await original_reserve(*args, **kwargs)

            svc._reservations.reserve = racing_reserve
            with pytest.raises(MemoryConflictError):
                await svc.propose_correction_if_version(
                    "memoria-ui", target, 0, "contenido corregido"
                )
            assert await count(db, "proposal_reservations") == 0
            assert await count(db, "memories WHERE status='proposed'") == 0
            assert await count(db, "proposal_shown_events") == shown_before
        finally:
            await db.close()

    async def test_race_gone_inside_txn_beats_rate_limit(
        self, tmp_path: Path
    ) -> None:
        db = await make_db(tmp_path)
        try:
            svc = service_for(db, Clock(NOW))
            target = await make_active(
                svc, db, "contenido original x3", Sensitivity.EVERYDAY
            )
            await exhaust_rate_limit(db, NOW)
            original_reserve = svc._reservations.reserve

            async def racing_reserve(*args, **kwargs):  # noqa: ANN002, ANN003
                def work(conn) -> None:  # noqa: ANN001
                    with transaction(conn):
                        conn.execute(
                            "DELETE FROM memories WHERE id = ?", (target,)
                        )

                await db.run(work)
                return await original_reserve(*args, **kwargs)

            svc._reservations.reserve = racing_reserve
            with pytest.raises(MemoryNotFoundError):
                await svc.propose_correction_if_version(
                    "memoria-ui", target, 0, "contenido corregido"
                )
            assert await count(db, "proposal_reservations") == 0
            assert await count(db, "memories WHERE status='proposed'") == 0
        finally:
            await db.close()

    async def test_rate_limited_only_with_valid_target(
        self, tmp_path: Path
    ) -> None:
        db = await make_db(tmp_path)
        try:
            svc = service_for(db, Clock(NOW))
            target = await make_active(
                svc, db, "contenido original x4", Sensitivity.EVERYDAY
            )
            await exhaust_rate_limit(db, NOW)
            with pytest.raises(ProposalRateLimitedError):
                await svc.propose_correction_if_version(
                    "memoria-ui", target, 0, "contenido corregido"
                )
            assert await count(db, "proposal_reservations") == 0
            assert await count(db, "memories WHERE status='proposed'") == 0
        finally:
            await db.close()

    async def test_target_changed_after_proposal_cannot_overwrite(
        self, tmp_path: Path
    ) -> None:
        db = await make_db(tmp_path)
        try:
            svc = service_for(db, Clock(NOW))
            target = await make_active(
                svc, db, "contenido original x5", Sensitivity.EVERYDAY
            )
            await svc.propose_correction_if_version(
                "memoria-ui", target, 0, "contenido corregido"
            )
            await bump_version(db, target)  # cambió después de proponer
            with pytest.raises(MemoryConflictError):
                await svc.confirm("memoria-ui")
            row = await svc._memories.get("max", target)
            assert svc._open(row).content == "contenido original x5"
        finally:
            await db.close()

    async def test_outcome_failure_before_reserve_no_side_effects(
        self, tmp_path: Path
    ) -> None:
        """El resultado se construye ANTES de reservar: si su construcción
        falla, NO queda reserva, propuesta ni evento (integridad post-commit)."""
        db = await make_db(tmp_path)
        try:
            svc = service_for(db, Clock(NOW))
            target = await make_active(
                svc, db, "contenido original x8", Sensitivity.EVERYDAY
            )

            def boom(*args, **kwargs):  # noqa: ANN002, ANN003
                raise RuntimeError("outcome boom")

            svc._outcome = boom
            with pytest.raises(RuntimeError):
                await svc.propose_correction_if_version(
                    "memoria-ui", target, 0, "contenido nuevo"
                )
            assert await count(db, "proposal_reservations") == 0
            assert await count(db, "memories WHERE status='proposed'") == 0
            assert await count(db, "proposal_shown_events") == 0
        finally:
            await db.close()

    async def test_conversational_propose_correction_unchanged(
        self, tmp_path: Path
    ) -> None:
        """La ruta conversacional conserva su conducta: fija la versión
        VIGENTE (no exige la vista) y sigue funcionando igual."""
        db = await make_db(tmp_path)
        try:
            svc = service_for(db, Clock(NOW))
            target = await make_active(
                svc, db, "contenido original x6", Sensitivity.EVERYDAY
            )
            await bump_version(db, target)  # versión vigente ahora es 1
            outcome = await svc.propose_correction(
                "s1", target, "contenido conversacional nuevo"
            )
            assert outcome.stage == "preview"
            result = await svc.confirm("s1")
            assert result.kind == "activated"
        finally:
            await db.close()


class TestActiveVersionOnConn:
    async def test_reads_only_active(self, tmp_path: Path) -> None:
        db = await make_db(tmp_path)
        try:
            svc = service_for(db, Clock(NOW))
            target = await make_active(
                svc, db, "contenido original x7", Sensitivity.EVERYDAY
            )

            def read(conn):  # noqa: ANN001
                return (
                    active_version_on_conn(conn, "max", target),
                    active_version_on_conn(conn, "max", "no-existe"),
                    active_version_on_conn(conn, "otro", target),
                )

            versions = await db.run(read)
            assert versions == (0, None, None)
        finally:
            await db.close()
