"""Pruebas del repositorio de recordatorios: estados, claims, eventos,
deduplicación y ciphertext-only. Sin cifrado real aquí (eso es del
servicio): el repo transporta bytes opacos."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from pydantic import ValidationError

from asuna.core.reminders.models import (
    DuplicateSubmissionError,
    MonthlyPolicy,
    Recurrence,
    RecurrenceKind,
    ReminderActionKind,
    ReminderEventKind,
    ToolEvidence,
)
from asuna.storage.db import Database
from asuna.storage.migrations_runner import apply_migrations
from asuna.storage.repos.reminders import (
    ReminderEventRow,
    ReminderRow,
    RemindersRepo,
)

NOW = datetime(2026, 7, 21, 12, 0, 0, tzinfo=timezone.utc)
FIRE = datetime(2026, 7, 22, 14, 0, 0, tzinfo=timezone.utc)
CIPHER = b"\x80fernet-opaco-\x81"
TRAP = "CONTENIDO-TRAMPA-PLANO"


@pytest.fixture
async def db(tmp_path: Path):
    database = Database(tmp_path / "asuna.db")
    await apply_migrations(database)
    yield database
    await database.close()


def reminder_row(
    reminder_id: str = "r1",
    status: str = "scheduled",
    next_fire: datetime | None = FIRE,
    **overrides: object,
) -> ReminderRow:
    values: dict[str, object] = {
        "id": reminder_id,
        "content_ciphertext": CIPHER,
        "timezone": "America/Mexico_City",
        "local_time": "2026-07-22 08:00",
        "recurrence_kind": "once",
        "next_fire_utc": next_fire,
        "status": status,
        "idempotency_key": f"reminder:{reminder_id}",
        "created_at": NOW,
        "updated_at": NOW,
    }
    values.update(overrides)
    return ReminderRow(**values)  # type: ignore[arg-type]


def event(
    reminder_id: str = "r1",
    kind: ReminderEventKind = ReminderEventKind.CONFIRMED,
    occurrence: datetime | None = None,
    missed: int = 0,
) -> ReminderEventRow:
    return ReminderEventRow(
        reminder_id=reminder_id,
        event_kind=kind.value,
        occurrence_utc=occurrence,
        missed_count=missed,
        occurred_at=NOW,
    )


class TestRowModels:
    def test_plaintext_content_is_rejected(self) -> None:
        with pytest.raises(ValidationError, match="bytes"):
            reminder_row(content_ciphertext=TRAP)  # type: ignore[arg-type]

    def test_unknown_status_and_event_rejected(self) -> None:
        with pytest.raises(ValidationError):
            reminder_row(status="volando")
        with pytest.raises(ValidationError):
            ReminderEventRow(
                reminder_id="r1", event_kind="inventado", occurred_at=NOW
            )

    def test_repr_hides_ciphertext(self) -> None:
        row = reminder_row()
        rendered = repr(row) + str(row)
        assert "fernet-opaco" not in rendered
        assert "content" not in rendered

    def test_recurrence_invariants(self) -> None:
        Recurrence(kind=RecurrenceKind.ONCE)
        Recurrence(kind=RecurrenceKind.DAILY, time_local="08:00")
        Recurrence(
            kind=RecurrenceKind.WEEKLY, time_local="08:00", days_of_week=(0, 3)
        )
        Recurrence(
            kind=RecurrenceKind.MONTHLY,
            time_local="09:30",
            day_of_month=31,
            monthly_policy=MonthlyPolicy.CLAMP_LAST_DAY,
        )
        Recurrence(kind=RecurrenceKind.INTERVAL, interval_seconds=3600)
        with pytest.raises(ValidationError):
            Recurrence(kind=RecurrenceKind.DAILY)  # sin hora
        with pytest.raises(ValidationError):
            Recurrence(kind=RecurrenceKind.MONTHLY, time_local="09:00", day_of_month=31)
        with pytest.raises(ValidationError):
            Recurrence(kind=RecurrenceKind.WEEKLY, time_local="08:00")
        with pytest.raises(ValidationError):
            Recurrence(
                kind=RecurrenceKind.WEEKLY, time_local="08:00", days_of_week=(7,)
            )
        with pytest.raises(ValidationError):
            Recurrence(kind=RecurrenceKind.INTERVAL, interval_seconds=30)

    def test_tool_evidence_is_structured_only(self) -> None:
        evidence = ToolEvidence(
            action_kind=ReminderActionKind.REMINDER_CREATED,
            action_id="r1",
            status="ok",
            occurred_at=NOW,
        )
        assert evidence.status == "ok"
        with pytest.raises(ValidationError):
            ToolEvidence(  # type: ignore[call-arg]
                action_kind=ReminderActionKind.REMINDER_CREATED,
                action_id="r1",
                status="ok",
                occurred_at=NOW,
                summary="texto libre prohibido",
            )


class TestInsertAndQuery:
    async def test_insert_with_event_roundtrip(self, db: Database) -> None:
        repo = RemindersRepo(db)
        await repo.insert(reminder_row(), event())
        stored = await repo.get("r1")
        assert stored is not None
        assert stored.content_ciphertext == CIPHER
        assert stored.next_fire_utc == FIRE
        assert stored.status == "scheduled"
        events = await repo.list_events("r1")
        assert [e.event_kind for e in events] == ["confirmed"]

    async def test_idempotency_key_unique(self, db: Database) -> None:
        repo = RemindersRepo(db)
        await repo.insert(reminder_row("r1"), event("r1"))
        with pytest.raises(Exception):
            await repo.insert(
                reminder_row("r2", idempotency_key="reminder:r1"),
                event("r2"),
            )
        # La transacción se revirtió completa: sin evento huérfano.
        assert await repo.list_events("r2") == []

    async def test_due_and_min_next_fire(self, db: Database) -> None:
        repo = RemindersRepo(db)
        await repo.insert(reminder_row("r1", next_fire=FIRE), event("r1"))
        later = FIRE + timedelta(hours=2)
        await repo.insert(reminder_row("r2", next_fire=later), event("r2"))
        due = await repo.due(now=FIRE + timedelta(minutes=1))
        assert [r.id for r in due] == ["r1"]
        assert await repo.min_next_fire() == FIRE

    async def test_no_plaintext_anywhere_in_sqlite(self, db: Database) -> None:
        # Decisión 1: el contenido trampa no aparece en NINGUNA columna.
        repo = RemindersRepo(db)
        await repo.insert(reminder_row(), event())
        for table in ("reminders", "reminder_events"):
            rows = await db.fetch_all(f"SELECT * FROM {table}")
            for row in rows:
                for key in row.keys():
                    assert TRAP not in str(row[key])


class TestClaims:
    async def test_claim_wins_once_and_records_event(
        self, db: Database
    ) -> None:
        repo = RemindersRepo(db)
        await repo.insert(reminder_row(), event())
        now = FIRE + timedelta(seconds=1)
        lease = now + timedelta(seconds=120)
        first = await repo.claim("r1", "worker-a", now, lease)
        assert first is not None
        assert first.status == "claimed"
        assert first.claimed_by == "worker-a"
        second = await repo.claim("r1", "worker-b", now, lease)
        assert second is None  # exactamente un ganador
        kinds = [e.event_kind for e in await repo.list_events("r1")]
        assert kinds.count("claimed") == 1

    async def test_future_reminder_is_not_claimable(
        self, db: Database
    ) -> None:
        repo = RemindersRepo(db)
        await repo.insert(reminder_row(), event())
        early = FIRE - timedelta(minutes=5)
        assert await repo.claim("r1", "w", early, early) is None

    async def test_concurrent_claims_one_winner(self, db: Database) -> None:
        repo = RemindersRepo(db)
        await repo.insert(reminder_row(), event())
        now = FIRE + timedelta(seconds=1)
        lease = now + timedelta(seconds=120)
        results = await asyncio.gather(
            repo.claim("r1", "w1", now, lease),
            repo.claim("r1", "w2", now, lease),
            repo.claim("r1", "w3", now, lease),
        )
        winners = [r for r in results if r is not None]
        assert len(winners) == 1

    async def test_expired_lease_recovery(self, db: Database) -> None:
        repo = RemindersRepo(db)
        await repo.insert(reminder_row(), event())
        now = FIRE + timedelta(seconds=1)
        stale_lease = now + timedelta(seconds=30)
        assert await repo.claim("r1", "muerto", now, stale_lease) is not None
        after = stale_lease + timedelta(seconds=1)
        recovered = await repo.recover_expired_leases(after)
        assert recovered == 1
        stored = await repo.get("r1")
        assert stored is not None
        assert stored.status == "scheduled"
        assert stored.attempt_count == 1  # el intento fallido cuenta
        # Y puede reclamarse de nuevo: al-menos-una-vez.
        assert await repo.claim("r1", "vivo", after, after) is not None
        kinds = [e.event_kind for e in await repo.list_events("r1")]
        assert "lease_recovered" in kinds


class TestTransitions:
    async def test_cancel_scheduled_succeeds_once(self, db: Database) -> None:
        repo = RemindersRepo(db)
        await repo.insert(reminder_row(), event())
        done = await repo.transition(
            "r1",
            ("scheduled", "delivered"),
            {"status": "cancelled", "next_fire_utc": None, "updated_at": NOW},
            event("r1", ReminderEventKind.CANCELLED),
        )
        assert done is True
        again = await repo.transition(
            "r1",
            ("scheduled", "delivered"),
            {"status": "cancelled", "updated_at": NOW},
            event("r1", ReminderEventKind.CANCELLED),
        )
        assert again is False  # precondición: nadie cancela dos veces
        kinds = [e.event_kind for e in await repo.list_events("r1")]
        assert kinds.count("cancelled") == 1  # sin evento huérfano

    async def test_cancel_loses_against_claim(self, db: Database) -> None:
        # Decisión 9: cancelado DESPUÉS de ser reclamado se resuelve por
        # precondición; el que pierde no escribe nada.
        repo = RemindersRepo(db)
        await repo.insert(reminder_row(), event())
        now = FIRE + timedelta(seconds=1)
        assert await repo.claim("r1", "w", now, now + timedelta(seconds=120)) is not None
        cancelled = await repo.transition(
            "r1",
            ("scheduled", "delivered"),  # claimed NO está permitido aquí
            {"status": "cancelled", "updated_at": now},
            event("r1", ReminderEventKind.CANCELLED),
        )
        assert cancelled is False

    async def test_unknown_update_column_rejected(self, db: Database) -> None:
        repo = RemindersRepo(db)
        await repo.insert(reminder_row(), event())
        with pytest.raises(ValueError, match="no permitidas"):
            await repo.transition(
                "r1",
                ("scheduled",),
                {"content_ciphertext": b"otro"},
                event("r1", ReminderEventKind.EDITED),
            )


class TestSubmissionDedup:
    async def test_submit_and_advance_atomic(self, db: Database) -> None:
        repo = RemindersRepo(db)
        await repo.insert(reminder_row(), event())
        now = FIRE + timedelta(seconds=1)
        claimed = await repo.claim("r1", "w", now, now + timedelta(seconds=120))
        assert claimed is not None
        done = await repo.submit_and_advance(
            "r1",
            FIRE,
            {
                "status": "delivered",
                "next_fire_utc": None,
                "claimed_by": None,
                "lease_expires_utc": None,
                "attempt_count": 0,
                "updated_at": now,
            },
            event("r1", ReminderEventKind.NOTIFICATION_SUBMITTED, FIRE),
        )
        assert done is True
        stored = await repo.get("r1")
        assert stored is not None and stored.status == "delivered"
        assert await repo.has_submission("r1", FIRE) is True

    async def test_duplicate_submission_is_impossible(
        self, db: Database
    ) -> None:
        repo = RemindersRepo(db)
        await repo.insert(reminder_row(), event())
        now = FIRE + timedelta(seconds=1)
        await repo.claim("r1", "w", now, now + timedelta(seconds=120))
        await repo.submit_and_advance(
            "r1",
            FIRE,
            {"status": "delivered", "updated_at": now},
            event("r1", ReminderEventKind.NOTIFICATION_SUBMITTED, FIRE),
        )
        # Simula un segundo trabajador que llega tarde a la MISMA ocurrencia.
        await repo.transition(
            "r1",
            ("delivered",),
            {"status": "claimed", "updated_at": now},
            event("r1", ReminderEventKind.CLAIMED, FIRE),
        )
        with pytest.raises(DuplicateSubmissionError):
            await repo.submit_and_advance(
                "r1",
                FIRE,
                {"status": "delivered", "updated_at": now},
                event("r1", ReminderEventKind.NOTIFICATION_SUBMITTED, FIRE),
            )
        # La transacción duplicada no escribió NADA (ni evento ni estado).
        events = await repo.list_events("r1")
        submitted = [
            e for e in events if e.event_kind == "notification_submitted"
        ]
        assert len(submitted) == 1

    async def test_submit_without_claim_precondition_fails(
        self, db: Database
    ) -> None:
        repo = RemindersRepo(db)
        await repo.insert(reminder_row(), event())
        done = await repo.submit_and_advance(
            "r1",
            FIRE,
            {"status": "delivered", "updated_at": NOW},
            event("r1", ReminderEventKind.NOTIFICATION_SUBMITTED, FIRE),
        )
        assert done is False  # sin claim no hay entrega
        assert await repo.has_submission("r1", FIRE) is False

    async def test_missed_count_stored_in_event(self, db: Database) -> None:
        repo = RemindersRepo(db)
        await repo.insert(reminder_row(), event())
        await repo.record_event(
            event("r1", ReminderEventKind.MISSED_SKIPPED, FIRE, missed=41)
        )
        stored = await repo.list_events("r1")
        assert stored[-1].missed_count == 41

    async def test_submit_with_extra_events_is_atomic(
        self, db: Database
    ) -> None:
        # notification_submitted + missed_skipped en UNA transacción.
        repo = RemindersRepo(db)
        await repo.insert(reminder_row(), event())
        now = FIRE + timedelta(seconds=1)
        await repo.claim("r1", "w", now, now + timedelta(seconds=120))
        done = await repo.submit_and_advance(
            "r1",
            FIRE,
            {"status": "delivered", "updated_at": now},
            event("r1", ReminderEventKind.NOTIFICATION_SUBMITTED, FIRE),
            extra_events=(
                event("r1", ReminderEventKind.MISSED_SKIPPED, FIRE, missed=7),
            ),
        )
        assert done is True
        kinds = [e.event_kind for e in await repo.list_events("r1")]
        assert kinds.count("notification_submitted") == 1
        assert kinds.count("missed_skipped") == 1

    async def test_failed_precondition_writes_no_extra_event(
        self, db: Database
    ) -> None:
        # Sin claim, la precondición falla y NADA se escribe: ni el evento
        # principal ni el missed_skipped extra (nada parcial).
        repo = RemindersRepo(db)
        await repo.insert(reminder_row(), event())
        done = await repo.submit_and_advance(
            "r1",
            FIRE,
            {"status": "delivered", "updated_at": NOW},
            event("r1", ReminderEventKind.NOTIFICATION_SUBMITTED, FIRE),
            extra_events=(
                event("r1", ReminderEventKind.MISSED_SKIPPED, FIRE, missed=5),
            ),
        )
        assert done is False
        kinds = [e.event_kind for e in await repo.list_events("r1")]
        assert "notification_submitted" not in kinds
        assert "missed_skipped" not in kinds

    async def test_transition_extra_event_rolls_back_together(
        self, db: Database
    ) -> None:
        repo = RemindersRepo(db)
        await repo.insert(reminder_row(), event())
        # Precondición imposible (estado inexistente): ni el evento
        # principal ni el extra se escriben.
        done = await repo.transition(
            "r1",
            ("delivered",),
            {"status": "failed", "updated_at": NOW},
            event("r1", ReminderEventKind.DELIVERY_FAILED),
            extra_events=(
                event("r1", ReminderEventKind.MISSED_SKIPPED, FIRE, missed=3),
            ),
        )
        assert done is False
        kinds = [e.event_kind for e in await repo.list_events("r1")]
        assert "delivery_failed" not in kinds
        assert "missed_skipped" not in kinds


class TestMinNextFire:
    async def test_backoff_lease_pushes_effective_instant(
        self, db: Database
    ) -> None:
        # Microfix 7: un scheduled en backoff (next_fire pasado, lease
        # futuro) reporta su instante REALMENTE reclamable = el lease.
        repo = RemindersRepo(db)
        past = FIRE
        lease = FIRE + timedelta(seconds=300)
        await repo.insert(
            reminder_row(next_fire=past, lease_expires_utc=lease), event()
        )
        assert await repo.min_next_fire() == lease

    async def test_null_lease_uses_next_fire(self, db: Database) -> None:
        repo = RemindersRepo(db)
        await repo.insert(reminder_row(next_fire=FIRE), event())
        assert await repo.min_next_fire() == FIRE

    async def test_min_across_several(self, db: Database) -> None:
        repo = RemindersRepo(db)
        # r1: en backoff hasta FIRE+300; r2: reclamable en FIRE+60.
        await repo.insert(
            reminder_row(
                "r1",
                next_fire=FIRE,
                lease_expires_utc=FIRE + timedelta(seconds=300),
            ),
            event("r1"),
        )
        await repo.insert(
            reminder_row("r2", next_fire=FIRE + timedelta(seconds=60)),
            event("r2"),
        )
        assert await repo.min_next_fire() == FIRE + timedelta(seconds=60)


class TestLastDeliveryOutcome:
    """C9: consulta del último intento de aviso (kind cerrado, sin contenido,
    frontera referencial por JOIN en una base de un solo dueño)."""

    async def test_sin_eventos(self, db: Database) -> None:
        repo = RemindersRepo(db)
        await repo.insert(reminder_row(), event("r1"))  # confirmed no cuenta
        assert await repo.last_delivery_outcome() is None

    async def test_ultimo_submitted(self, db: Database) -> None:
        repo = RemindersRepo(db)
        await repo.insert(reminder_row(), event("r1"))
        await repo.record_event(
            event("r1", ReminderEventKind.DELIVERY_FAILED, FIRE)
        )
        await repo.record_event(
            event("r1", ReminderEventKind.NOTIFICATION_SUBMITTED, FIRE)
        )
        assert await repo.last_delivery_outcome() == "notification_submitted"

    async def test_ultimo_failed_aunque_haya_reintento_futuro(
        self, db: Database
    ) -> None:
        repo = RemindersRepo(db)
        # Recordatorio con reintento FUTURO programado (scheduled, backoff):
        # el último evento sigue mandando; el futuro no se consulta.
        await repo.insert(
            reminder_row("r1", next_fire=FIRE + timedelta(hours=1)),
            event("r1"),
        )
        await repo.record_event(
            event("r1", ReminderEventKind.NOTIFICATION_SUBMITTED, FIRE)
        )
        await repo.record_event(
            event("r1", ReminderEventKind.DELIVERY_FAILED, FIRE)
        )
        assert await repo.last_delivery_outcome() == "delivery_failed"

    async def test_evento_huerfano_jamas_influye(self, db: Database) -> None:
        repo = RemindersRepo(db)
        await repo.insert(reminder_row(), event("r1"))
        await repo.record_event(
            event("r1", ReminderEventKind.NOTIFICATION_SUBMITTED, FIRE)
        )
        # Evento de un recordatorio INEXISTENTE (sin FK en el esquema): más
        # reciente por id, pero el JOIN lo excluye.
        await repo.record_event(
            event("fantasma", ReminderEventKind.DELIVERY_FAILED, FIRE)
        )
        assert await repo.last_delivery_outcome() == "notification_submitted"

    async def test_solo_kind_sin_columnas_privadas(self, db: Database) -> None:
        repo = RemindersRepo(db)
        await repo.insert(reminder_row(), event("r1"))
        await repo.record_event(
            event("r1", ReminderEventKind.DELIVERY_FAILED, FIRE)
        )
        original = db.fetch_one
        captured: dict[str, str] = {}

        async def spy(sql, *args, **kwargs):  # noqa: ANN002, ANN003
            captured["sql"] = sql
            return await original(sql, *args, **kwargs)

        db.fetch_one = spy  # type: ignore[method-assign]
        try:
            kind = await repo.last_delivery_outcome()
        finally:
            db.fetch_one = original  # type: ignore[method-assign]
        assert kind == "delivery_failed"
        sql = captured["sql"]
        # SOLO el kind: sin ciphertext, sin IDs de salida, sin occurrence,
        # sin detail_kind, sin contenido.
        assert sql.lstrip().startswith("SELECT e.event_kind")
        for prohibido in ("ciphertext", "detail_kind", "occurrence", "*"):
            assert prohibido not in sql
