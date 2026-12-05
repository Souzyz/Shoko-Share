"""Pruebas de la composición del contexto de memoria working."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from asuna.memory.context import (
    WORKING_CONTEXT_HEADER,
    compose_working_context,
)
from asuna.storage.repos.memory_records import MemoryRecordRow

NOW = datetime(2026, 7, 19, 12, 0, 0, tzinfo=timezone.utc)


def record(
    content: str,
    minutes_ago: int = 0,
    record_id: str | None = None,
    category: str = "conversacion",
    level: str = "working",
    status: str = "active",
    expired: bool = False,
) -> MemoryRecordRow:
    created = NOW - timedelta(minutes=minutes_ago)
    expires = created - timedelta(minutes=1) if expired else NOW + timedelta(hours=1)
    return MemoryRecordRow(
        id=record_id or f"id-{content}",
        level=level,  # type: ignore[arg-type]
        category=category,
        content=content,
        source="conversation",
        created_at=created,
        expires_at=expires if level != "durable" else None,
        status=status,  # type: ignore[arg-type]
    )


class TestComposition:
    def test_recent_first_and_marked_temporal(self) -> None:
        block = compose_working_context(
            [record("vieja", minutes_ago=30), record("nueva", minutes_ago=1)],
            now=NOW,
        )
        assert block.startswith(WORKING_CONTEXT_HEADER)
        assert "Contexto temporal" in block
        assert block.index("nueva") < block.index("vieja")

    def test_deterministic_given_same_input(self) -> None:
        records = [
            record("a", minutes_ago=5),
            record("b", minutes_ago=5),
            record("c", minutes_ago=2),
        ]
        assert compose_working_context(records, now=NOW) == (
            compose_working_context(list(reversed(records)), now=NOW)
        )

    def test_no_internal_metadata_leaks(self) -> None:
        row = record("dato de contexto", record_id="uuid-interno-123")
        block = compose_working_context([row], now=NOW)
        assert "uuid-interno-123" not in block
        assert "2026-07-19" not in block  # sin timestamps completos
        assert "conversation" not in block  # source es metadato interno
        assert "(conversacion) dato de contexto" in block

    def test_empty_input_gives_empty_block(self) -> None:
        assert compose_working_context([], now=NOW) == ""


class TestLimits:
    def test_char_limit_applies_to_whole_block(self) -> None:
        records = [record(f"nota {i}", minutes_ago=i) for i in range(50)]
        block = compose_working_context(records, max_chars=400, now=NOW)
        assert 0 < len(block) <= 400

    def test_most_recent_survive_truncation(self) -> None:
        records = [
            record("la más nueva", minutes_ago=0),
            record("intermedia", minutes_ago=10),
            record("la más vieja de todas con texto largo" * 3, minutes_ago=20),
        ]
        limit = len(WORKING_CONTEXT_HEADER) + 60
        block = compose_working_context(records, max_chars=limit, now=NOW)
        assert "la más nueva" in block
        assert "la más vieja" not in block

    def test_nothing_fits_gives_empty_block(self) -> None:
        block = compose_working_context(
            [record("x" * 500)], max_chars=len(WORKING_CONTEXT_HEADER) + 5, now=NOW
        )
        assert block == ""

    def test_invalid_limit_rejected(self) -> None:
        with pytest.raises(ValueError, match="max_chars"):
            compose_working_context([], max_chars=0, now=NOW)

    def test_default_limit_is_the_configured_one(self) -> None:
        from asuna.config.settings import AsunaSettings

        settings = AsunaSettings(_env_file=None)  # type: ignore[call-arg]
        records = [
            record("nota de relleno " + "x" * 100, minutes_ago=i)
            for i in range(100)
        ]
        block = compose_working_context(records, now=NOW)
        assert 0 < len(block) <= settings.memory.max_context_chars
        explicit = compose_working_context(
            records, max_chars=settings.memory.max_context_chars, now=NOW
        )
        assert block == explicit


class TestDefensiveFiltering:
    def test_expired_and_foreign_records_are_dropped(self) -> None:
        block = compose_working_context(
            [
                record("vigente"),
                record("vencida", expired=True),
                record("propuesta", status="proposed"),
                record("durable", level="durable"),
            ],
            now=NOW,
        )
        assert "vigente" in block
        for dropped in ("vencida", "propuesta", "durable"):
            assert dropped not in block

    def test_records_are_not_modified(self) -> None:
        row = record("intacta")
        before = row.model_dump()
        compose_working_context([row], now=NOW)
        assert row.model_dump() == before

    def test_naive_now_rejected(self) -> None:
        with pytest.raises(ValueError, match="zona horaria"):
            compose_working_context([], now=datetime(2026, 7, 19, 12, 0))
