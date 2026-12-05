"""Pruebas del servicio de memoria working."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from asuna.config.settings import AsunaSettings
from asuna.memory.store import (
    InvalidMemoryContentError,
    WorkingMemoryService,
)
from asuna.storage.db import Database
from asuna.storage.migrations_runner import apply_migrations
from asuna.storage.repos.memory_records import MemoryRecordsRepo

NOW = datetime(2026, 7, 19, 12, 0, 0, tzinfo=timezone.utc)


@pytest.fixture
async def repo(tmp_path: Path):
    database = Database(tmp_path / "asuna.db")
    await apply_migrations(database)
    yield MemoryRecordsRepo(database)
    await database.close()


def make_service(repo: MemoryRecordsRepo, **kwargs: object) -> WorkingMemoryService:
    kwargs.setdefault("ttl_hours", 36)
    return WorkingMemoryService(repo, **kwargs)  # type: ignore[arg-type]


class TestTtl:
    async def test_ttl_comes_from_settings_value(
        self, repo: MemoryRecordsRepo
    ) -> None:
        settings = AsunaSettings(_env_file=None)  # type: ignore[call-arg]
        service = make_service(
            repo, ttl_hours=settings.ttl.working_memory_hours
        )
        record = await service.remember("nota de prueba", now=NOW)
        assert record.expires_at == NOW + timedelta(hours=36)
        assert record.level == "working"

    async def test_expiration_and_purge(self, repo: MemoryRecordsRepo) -> None:
        service = make_service(repo)
        await service.remember("se vence", now=NOW - timedelta(hours=37))
        await service.remember("sigue viva", now=NOW)
        alive = await service.recent(now=NOW)
        assert [r.content for r in alive] == ["sigue viva"]
        purged = await service.purge_expired(now=NOW)
        assert purged == 1
        assert len(await repo.list()) == 1


class TestValidation:
    async def test_empty_content_rejected(self, repo: MemoryRecordsRepo) -> None:
        service = make_service(repo)
        with pytest.raises(InvalidMemoryContentError, match="vacío"):
            await service.remember("   ", now=NOW)

    async def test_oversized_content_rejected(
        self, repo: MemoryRecordsRepo
    ) -> None:
        service = make_service(repo, max_content_chars=50)
        with pytest.raises(InvalidMemoryContentError, match="excede"):
            await service.remember("x" * 51, now=NOW)
        record = await service.remember("y" * 50, now=NOW)
        assert len(record.content) == 50

    async def test_naive_datetime_rejected(self, repo: MemoryRecordsRepo) -> None:
        service = make_service(repo)
        with pytest.raises(InvalidMemoryContentError, match="zona horaria"):
            await service.remember("nota", now=datetime(2026, 7, 19, 12, 0))

    async def test_daily_or_durable_creation_is_impossible(
        self, repo: MemoryRecordsRepo
    ) -> None:
        service = make_service(repo)
        with pytest.raises(TypeError):
            await service.remember("nota", level="daily", now=NOW)  # type: ignore[call-arg]
        with pytest.raises(TypeError):
            await service.remember("nota", level="durable", now=NOW)  # type: ignore[call-arg]
        record = await service.remember("nota", now=NOW)
        assert record.level == "working"
        assert not hasattr(service, "promote")


class TestSecrets:
    async def test_pattern_secrets_rejected_without_echo(
        self, repo: MemoryRecordsRepo
    ) -> None:
        service = make_service(repo)
        trap = "mi clave es sk-TRAMPAmemoria1234567"
        with pytest.raises(InvalidMemoryContentError) as excinfo:
            await service.remember(trap, now=NOW)
        assert "sk-TRAMPAmemoria1234567" not in str(excinfo.value)
        assert len(await repo.list()) == 0

    async def test_known_secrets_rejected(self, repo: MemoryRecordsRepo) -> None:
        service = make_service(
            repo, known_secrets=("VALOR-MAESTRO-TRAMPA-SIN-FORMA",)
        )
        with pytest.raises(InvalidMemoryContentError):
            await service.remember(
                "anota esto: VALOR-MAESTRO-TRAMPA-SIN-FORMA", now=NOW
            )

    async def test_ordinary_content_is_not_blocked(
        self, repo: MemoryRecordsRepo
    ) -> None:
        service = make_service(repo)
        record = await service.remember(
            "A el usuario le gusta estudiar con música tranquila", now=NOW
        )
        assert record.content.startswith("A el usuario")


class TestConfiguredLimits:
    async def test_content_limit_comes_from_settings(
        self, repo: MemoryRecordsRepo
    ) -> None:
        settings = AsunaSettings(_env_file=None)  # type: ignore[call-arg]
        assert settings.memory.max_working_content_chars == 4000
        assert settings.memory.max_context_chars == 6000
        service = WorkingMemoryService(
            repo,
            ttl_hours=settings.ttl.working_memory_hours,
            memory=settings.memory,
        )
        with pytest.raises(InvalidMemoryContentError, match="4000"):
            await service.remember("x" * 4001, now=NOW)


class TestIdempotency:
    async def test_same_key_returns_existing_record(
        self, repo: MemoryRecordsRepo
    ) -> None:
        service = make_service(repo)
        first = await service.remember(
            "nota única", idempotency_key="msg-123", now=NOW
        )
        second = await service.remember(
            "nota única", idempotency_key="msg-123", now=NOW
        )
        assert first.id == second.id
        assert len(await repo.list()) == 1

    async def test_keys_are_namespaced_without_duplication(
        self, repo: MemoryRecordsRepo
    ) -> None:
        service = make_service(repo)
        record = await service.remember(
            "nota", idempotency_key="msg-9", now=NOW
        )
        assert record.origin_ref == "working:msg-9"
        # Un valor ya normalizado no gana un segundo prefijo.
        same = await service.remember(
            "nota", idempotency_key="working:msg-9", now=NOW
        )
        assert same.id == record.id
        assert same.origin_ref == "working:msg-9"
        assert len(await repo.list()) == 1

    async def test_namespace_avoids_collisions_with_foreign_origin_refs(
        self, repo: MemoryRecordsRepo
    ) -> None:
        from asuna.storage.repos.memory_records import MemoryRecordRow

        # Un registro ajeno (p. ej. futuro resumen de Gmail) usa el mismo
        # identificador crudo como origin_ref.
        foreign = MemoryRecordRow(
            id="ajeno-1",
            level="working",
            category="externo",
            content="registro ajeno",
            source="tool",
            created_at=NOW,
            expires_at=NOW + timedelta(hours=1),
            origin_ref="msg-9",
        )
        await repo.insert(foreign)
        service = make_service(repo)
        record = await service.remember(
            "nota propia", idempotency_key="msg-9", now=NOW
        )
        assert record.id != foreign.id
        assert record.origin_ref == "working:msg-9"
        assert len(await repo.list()) == 2

    async def test_without_key_duplicates_are_allowed(
        self, repo: MemoryRecordsRepo
    ) -> None:
        service = make_service(repo)
        await service.remember("misma nota", now=NOW)
        await service.remember("misma nota", now=NOW)
        assert len(await repo.list()) == 2


class TestListingAndDeletion:
    async def test_deterministic_order(self, repo: MemoryRecordsRepo) -> None:
        service = make_service(repo)
        for offset in (2, 0, 1):
            await service.remember(
                f"nota {offset}", now=NOW + timedelta(minutes=offset)
            )
        listed = await service.recent(now=NOW + timedelta(hours=1))
        assert [r.content for r in listed] == ["nota 0", "nota 1", "nota 2"]

    async def test_limit_keeps_most_recent(self, repo: MemoryRecordsRepo) -> None:
        service = make_service(repo)
        for offset in range(5):
            await service.remember(
                f"nota {offset}", now=NOW + timedelta(minutes=offset)
            )
        listed = await service.recent(limit=2, now=NOW + timedelta(hours=1))
        assert [r.content for r in listed] == ["nota 3", "nota 4"]

    async def test_explicit_forget(self, repo: MemoryRecordsRepo) -> None:
        service = make_service(repo)
        record = await service.remember("olvídame", now=NOW)
        assert await service.forget(record.id) is True
        assert await service.forget(record.id) is False
        assert await service.recent(now=NOW) == []


class TestPrivacy:
    async def test_memory_content_never_reaches_logs(
        self,
        repo: MemoryRecordsRepo,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        service = make_service(repo)
        with caplog.at_level(logging.DEBUG):
            record = await service.remember(
                "CONTENIDO-PRIVADO-TRAMPA de la vida del usuario", now=NOW
            )
            await service.recent(now=NOW)
            await service.forget(record.id)
            await service.purge_expired(now=NOW)
        assert "CONTENIDO-PRIVADO-TRAMPA" not in caplog.text
        assert "Recuerdo working creado" in caplog.text
