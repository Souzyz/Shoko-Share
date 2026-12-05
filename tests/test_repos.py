"""Pruebas de los repositorios tipados sobre el esquema 0001 real."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from pydantic import ValidationError

from asuna.storage.db import Database
from asuna.storage.migrations_runner import apply_migrations
from asuna.storage.repos.memory_records import MemoryRecordRow, MemoryRecordsRepo
from asuna.storage.repos.oauth_tokens import OAuthTokenRow, OAuthTokensRepo
from asuna.storage.repos.schema_migrations import SchemaMigrationsRepo
from asuna.storage.repos.session_state import SessionStateRow, SessionStateRepo
from asuna.storage.repos.tool_cache import ToolCacheRow, ToolCacheRepo
from asuna.storage.repos.usage_costs import UsageCostRow, UsageCostsRepo
from asuna.storage.timefmt import to_utc_iso
from migraciones_esperadas import MIGRACIONES_PUBLICADAS

NOW = datetime(2026, 7, 19, 12, 0, 0, tzinfo=timezone.utc)


@pytest.fixture
async def db(tmp_path: Path):
    database = Database(tmp_path / "asuna.db")
    await apply_migrations(database)
    yield database
    await database.close()


def working_record(record_id: str = "r1", **overrides: object) -> MemoryRecordRow:
    values: dict[str, object] = {
        "id": record_id,
        "level": "working",
        "category": "charla",
        "content": "contenido de prueba",
        "source": "conversation",
        "created_at": NOW,
        "expires_at": NOW + timedelta(hours=36),
    }
    values.update(overrides)
    return MemoryRecordRow(**values)  # type: ignore[arg-type]


class TestMemoryRecords:
    async def test_crud_roundtrip(self, db: Database) -> None:
        repo = MemoryRecordsRepo(db)
        record = working_record()
        await repo.insert(record)
        loaded = await repo.get("r1")
        assert loaded == record
        assert await repo.delete("r1") is True
        assert await repo.get("r1") is None
        assert await repo.delete("r1") is False

    async def test_datetimes_come_back_in_utc(self, db: Database) -> None:
        repo = MemoryRecordsRepo(db)
        cdmx = timezone(timedelta(hours=-6))
        local_created = datetime(2026, 7, 19, 6, 0, 0, tzinfo=cdmx)
        await repo.insert(
            working_record(created_at=local_created, expires_at=NOW)
        )
        loaded = await repo.get("r1")
        assert loaded is not None
        assert loaded.created_at.tzinfo == timezone.utc
        assert loaded.created_at == local_created  # mismo instante, en UTC

    async def test_naive_datetime_is_rejected(self, db: Database) -> None:
        repo = MemoryRecordsRepo(db)
        record = working_record(created_at=datetime(2026, 7, 19, 12, 0, 0))
        with pytest.raises(ValueError, match="zona horaria"):
            await repo.insert(record)

    async def test_model_requires_expiry_outside_durable(self) -> None:
        with pytest.raises(ValidationError, match="durable"):
            working_record(expires_at=None)
        durable = working_record(level="durable", expires_at=None)
        assert durable.expires_at is None

    async def test_duplicate_id_violates_uniqueness(self, db: Database) -> None:
        repo = MemoryRecordsRepo(db)
        await repo.insert(working_record())
        with pytest.raises(sqlite3.IntegrityError):
            await repo.insert(working_record())

    async def test_list_filters_by_level_and_status(self, db: Database) -> None:
        repo = MemoryRecordsRepo(db)
        await repo.insert(working_record("w1"))
        await repo.insert(
            working_record("d1", level="daily", status="proposed")
        )
        assert [r.id for r in await repo.list()] == ["w1", "d1"]
        assert [r.id for r in await repo.list(level="working")] == ["w1"]
        assert [r.id for r in await repo.list(status="proposed")] == ["d1"]
        assert await repo.list(level="durable") == []

    async def test_update_status(self, db: Database) -> None:
        repo = MemoryRecordsRepo(db)
        await repo.insert(working_record(status="proposed"))
        assert await repo.update_status("r1", "active") is True
        loaded = await repo.get("r1")
        assert loaded is not None and loaded.status == "active"
        assert await repo.update_status("no_existe", "active") is False

    async def test_delete_expired_purges_only_the_expired(
        self, db: Database
    ) -> None:
        repo = MemoryRecordsRepo(db)
        await repo.insert(
            working_record("vencido", expires_at=NOW - timedelta(hours=1))
        )
        await repo.insert(
            working_record("vigente", expires_at=NOW + timedelta(hours=1))
        )
        await repo.insert(
            working_record("eterno", level="durable", expires_at=None)
        )
        purged = await repo.delete_expired(NOW)
        assert purged == 1
        remaining = {r.id for r in await repo.list()}
        assert remaining == {"vigente", "eterno"}


class TestSessionState:
    async def test_upsert_get_update_delete(self, db: Database) -> None:
        repo = SessionStateRepo(db)
        state = SessionStateRow(
            session_id="s1",
            summary="resumen",
            recent_turns=[{"role": "user", "text": "hola"}],
            language="es",
            updated_at=NOW,
        )
        await repo.upsert(state)
        # created_at se fija al INSERTAR desde updated_at (0010) y se lee poblado.
        assert await repo.get("s1") == state.model_copy(update={"created_at": NOW})

        updated = SessionStateRow(
            session_id="s1",
            summary="resumen nuevo",
            recent_turns=[{"role": "user", "text": "hola"}, {"role": "assistant", "text": "qué tal"}],
            language="en",
            updated_at=NOW + timedelta(minutes=5),
        )
        await repo.upsert(updated)
        loaded = await repo.get("s1")
        # created_at NO se reescribe en un upsert: sigue anclado al primer INSERT.
        assert loaded == updated.model_copy(update={"created_at": NOW})
        # El upsert reemplaza, no duplica.
        rows = await db.fetch_all("SELECT COUNT(*) AS n FROM session_state")
        assert rows[0]["n"] == 1

        assert await repo.delete("s1") is True
        assert await repo.get("s1") is None
        assert await repo.delete("s1") is False

    async def test_missing_session_returns_none(self, db: Database) -> None:
        assert await SessionStateRepo(db).get("nada") is None


class TestToolCache:
    async def test_upsert_get_and_expiry_flag(self, db: Database) -> None:
        repo = ToolCacheRepo(db)
        entry = ToolCacheRow(
            cache_key="calendar.today",
            payload={"events": [{"title": "Cálculo", "at": "10:00"}]},
            fetched_at=NOW,
            expires_at=NOW + timedelta(minutes=30),
            source="live",
        )
        await repo.upsert(entry)
        loaded = await repo.get("calendar.today")
        assert loaded == entry
        assert loaded is not None
        assert loaded.is_expired(NOW + timedelta(minutes=29)) is False
        assert loaded.is_expired(NOW + timedelta(minutes=30)) is True

    async def test_get_returns_expired_entries_for_stale_policy(
        self, db: Database
    ) -> None:
        repo = ToolCacheRepo(db)
        await repo.upsert(
            ToolCacheRow(
                cache_key="k",
                payload={},
                fetched_at=NOW - timedelta(hours=2),
                expires_at=NOW - timedelta(hours=1),
            )
        )
        loaded = await repo.get("k")
        assert loaded is not None and loaded.is_expired(NOW) is True

    async def test_delete_expired(self, db: Database) -> None:
        repo = ToolCacheRepo(db)
        await repo.upsert(
            ToolCacheRow(
                cache_key="viejo",
                payload={},
                fetched_at=NOW - timedelta(hours=2),
                expires_at=NOW - timedelta(hours=1),
            )
        )
        await repo.upsert(
            ToolCacheRow(
                cache_key="fresco",
                payload={},
                fetched_at=NOW,
                expires_at=NOW + timedelta(minutes=30),
            )
        )
        assert await repo.delete_expired(NOW) == 1
        assert await repo.get("viejo") is None
        assert await repo.get("fresco") is not None

    async def test_upsert_replaces(self, db: Database) -> None:
        repo = ToolCacheRepo(db)
        for source in ("live", "cache"):
            await repo.upsert(
                ToolCacheRow(
                    cache_key="k",
                    payload={"v": source},
                    fetched_at=NOW,
                    expires_at=NOW + timedelta(minutes=30),
                    source=source,  # type: ignore[arg-type]
                )
            )
        loaded = await repo.get("k")
        assert loaded is not None
        assert loaded.payload == {"v": "cache"} and loaded.source == "cache"


class TestOAuthTokens:
    async def test_roundtrip_returns_exact_bytes(self, db: Database) -> None:
        repo = OAuthTokensRepo(db)
        ciphertext = b"gAAAAA-material-cifrado-\x00\xff\xfe"
        token = OAuthTokenRow(
            provider="google",
            ciphertext=ciphertext,
            scopes=["calendar.readonly"],
            updated_at=NOW,
        )
        await repo.upsert(token)
        loaded = await repo.get("google")
        assert loaded is not None
        assert loaded.ciphertext == ciphertext
        assert isinstance(loaded.ciphertext, bytes)
        assert loaded.scopes == ["calendar.readonly"]

    async def test_plaintext_str_is_rejected(self) -> None:
        with pytest.raises(ValidationError):
            OAuthTokenRow(
                provider="google",
                ciphertext="token-en-claro",  # type: ignore[arg-type]
                scopes=[],
                updated_at=NOW,
            )

    async def test_upsert_replaces_per_provider(self, db: Database) -> None:
        repo = OAuthTokensRepo(db)
        for payload in (b"primero", b"segundo"):
            await repo.upsert(
                OAuthTokenRow(
                    provider="google",
                    ciphertext=payload,
                    scopes=["calendar.readonly"],
                    updated_at=NOW,
                )
            )
        loaded = await repo.get("google")
        assert loaded is not None and loaded.ciphertext == b"segundo"
        rows = await db.fetch_all("SELECT COUNT(*) AS n FROM oauth_tokens")
        assert rows[0]["n"] == 1

    async def test_missing_and_delete(self, db: Database) -> None:
        repo = OAuthTokensRepo(db)
        assert await repo.get("nadie") is None
        assert await repo.delete("nadie") is False

    async def test_stored_value_is_not_plaintext_readable(
        self, db: Database
    ) -> None:
        # Inspección directa de la base: lo guardado es el ciphertext opaco,
        # no un token legible (la prueba de cifrado real llega con security/).
        repo = OAuthTokensRepo(db)
        await repo.upsert(
            OAuthTokenRow(
                provider="google",
                ciphertext=b"\x80\x81\x82opaco",
                scopes=[],
                updated_at=NOW,
            )
        )
        row = await db.fetch_one("SELECT ciphertext FROM oauth_tokens")
        assert row is not None
        assert isinstance(row["ciphertext"], bytes)
        assert row["ciphertext"] == b"\x80\x81\x82opaco"


class TestUsageCosts:
    def cost(self, day: str, amount: float) -> UsageCostRow:
        return UsageCostRow(
            occurred_at=NOW,
            day=day,
            provider="fake",
            model="fake-1",
            input_tokens=100,
            output_tokens=50,
            cost_mxn=amount,
        )

    async def test_add_and_list_day(self, db: Database) -> None:
        repo = UsageCostsRepo(db)
        first = await repo.add(self.cost("2026-07-19", 1.5))
        second = await repo.add(self.cost("2026-07-19", 2.5))
        assert second == first + 1
        rows = await repo.list_day("2026-07-19")
        assert [r.cost_mxn for r in rows] == [1.5, 2.5]
        assert rows[0].id == first
        assert rows[0].occurred_at == NOW

    async def test_latency_roundtrip_and_unknown(self, db: Database) -> None:
        repo = UsageCostsRepo(db)
        with_latency = self.cost("2026-07-19", 0.0).model_copy(
            update={"latency_ms": 850}
        )
        await repo.add(with_latency)
        await repo.add(self.cost("2026-07-19", 0.0))  # latencia desconocida
        rows = await repo.list_day("2026-07-19")
        assert [r.latency_ms for r in rows] == [850, None]

    async def test_negative_latency_rejected_by_model(self) -> None:
        with pytest.raises(ValidationError):
            UsageCostRow(
                occurred_at=NOW,
                day="2026-07-19",
                provider="fake",
                latency_ms=-1,
            )

    async def test_daily_and_monthly_totals(self, db: Database) -> None:
        repo = UsageCostsRepo(db)
        await repo.add(self.cost("2026-07-18", 1.0))
        await repo.add(self.cost("2026-07-19", 2.0))
        await repo.add(self.cost("2026-07-19", 3.0))
        await repo.add(self.cost("2026-06-30", 10.0))
        assert await repo.total_cost_for_day("2026-07-19") == 5.0
        assert await repo.total_cost_for_day("2026-07-17") == 0.0
        assert await repo.total_cost_for_month("2026-07") == 6.0
        assert await repo.total_cost_for_month("2026-06") == 10.0

    async def test_invalid_day_and_month_are_rejected(self, db: Database) -> None:
        repo = UsageCostsRepo(db)
        with pytest.raises(ValidationError):
            self.cost("19-07-2026", 1.0)
        with pytest.raises(ValueError, match="AAAA-MM"):
            await repo.total_cost_for_month("julio")

    async def test_negative_values_rejected_by_model(self) -> None:
        with pytest.raises(ValidationError):
            UsageCostRow(
                occurred_at=NOW,
                day="2026-07-19",
                provider="fake",
                cost_mxn=-0.5,
            )


class TestSchemaMigrations:
    async def test_lists_the_applied_migrations(self, db: Database) -> None:
        repo = SchemaMigrationsRepo(db)
        applied = await repo.list_applied()
        assert [m.name for m in applied] == MIGRACIONES_PUBLICADAS
        assert all(m.applied_at.tzinfo is not None for m in applied)

    async def test_is_applied_and_last_applied(self, db: Database) -> None:
        repo = SchemaMigrationsRepo(db)
        assert await repo.is_applied("0001_init.sql") is True
        assert await repo.is_applied("0099_futura.sql") is False
        last = await repo.last_applied()
        assert last is not None
        assert last.name == MIGRACIONES_PUBLICADAS[-1]

    async def test_repo_is_read_only_by_design(self, db: Database) -> None:
        repo = SchemaMigrationsRepo(db)
        for forbidden in ("insert", "upsert", "update", "delete", "add"):
            assert not hasattr(repo, forbidden)


class TestUtcConsistency:
    async def test_all_stored_timestamps_are_utc_iso(self, db: Database) -> None:
        await MemoryRecordsRepo(db).insert(working_record())
        await SessionStateRepo(db).upsert(
            SessionStateRow(session_id="s1", updated_at=NOW)
        )
        await OAuthTokensRepo(db).upsert(
            OAuthTokenRow(
                provider="google", ciphertext=b"x", scopes=[], updated_at=NOW
            )
        )
        stored = [
            (await db.fetch_one("SELECT created_at AS t FROM memory_records")),
            (await db.fetch_one("SELECT updated_at AS t FROM session_state")),
            (await db.fetch_one("SELECT updated_at AS t FROM oauth_tokens")),
        ]
        for row in stored:
            assert row is not None
            assert row["t"] == to_utc_iso(NOW)
            assert row["t"].endswith("+00:00")
