"""Pruebas del servicio de sesión persistente."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from asuna.config.settings import AsunaSettings, SessionSettings
from asuna.core.session import (
    CorruptSessionError,
    InvalidTurnError,
    SessionError,
    SessionService,
)
from asuna.storage.db import Database
from asuna.storage.migrations_runner import apply_migrations
from asuna.storage.repos.session_state import SessionStateRepo

NOW = datetime(2026, 7, 19, 12, 0, 0, tzinfo=timezone.utc)


@pytest.fixture
async def db(tmp_path: Path):
    database = Database(tmp_path / "asuna.db")
    await apply_migrations(database)
    yield database
    await database.close()


def make_service(db: Database, **settings_overrides: object) -> SessionService:
    settings = SessionSettings(**settings_overrides)  # type: ignore[arg-type]
    return SessionService(SessionStateRepo(db), session=settings)


class TestBasics:
    async def test_new_session_is_empty(self, db: Database) -> None:
        service = make_service(db)
        snapshot = await service.load("s1")
        assert snapshot.session_id == "s1"
        assert snapshot.turns == ()
        assert snapshot.summary == ""

    async def test_append_user_and_assistant(self, db: Database) -> None:
        service = make_service(db)
        await service.append_turn("s1", "user", "hola", at=NOW)
        snapshot = await service.append_turn(
            "s1", "assistant", "¿qué tal, el usuario?", at=NOW + timedelta(seconds=5)
        )
        assert [t.role for t in snapshot.turns] == ["user", "assistant"]
        assert snapshot.turns[0].at.tzinfo == timezone.utc

    async def test_settings_defaults_registered(self) -> None:
        settings = AsunaSettings(_env_file=None)  # type: ignore[call-arg]
        assert settings.session.max_recent_turns == 20
        assert settings.session.max_turn_chars == 8000
        assert settings.session.max_summary_chars == 12000


class TestValidation:
    async def test_invalid_roles_rejected(self, db: Database) -> None:
        service = make_service(db)
        for role in ("tool", "persona", "otro"):
            with pytest.raises(InvalidTurnError, match="Rol inválido"):
                await service.append_turn("s1", role, "texto", at=NOW)

    async def test_system_messages_rejected(self, db: Database) -> None:
        service = make_service(db)
        with pytest.raises(InvalidTurnError, match="sistema"):
            await service.append_turn("s1", "system", "instrucciones", at=NOW)

    async def test_empty_and_oversized_content(self, db: Database) -> None:
        service = make_service(db, max_turn_chars=50)
        with pytest.raises(InvalidTurnError, match="vacío"):
            await service.append_turn("s1", "user", "   ", at=NOW)
        with pytest.raises(InvalidTurnError, match="excede"):
            await service.append_turn("s1", "user", "x" * 51, at=NOW)

    async def test_naive_timestamp_rejected(self, db: Database) -> None:
        service = make_service(db)
        with pytest.raises(InvalidTurnError, match="zona horaria"):
            await service.append_turn(
                "s1", "user", "hola", at=datetime(2026, 7, 19, 12, 0)
            )

    async def test_known_secrets_rejected(self, db: Database) -> None:
        service = SessionService(
            SessionStateRepo(db),
            session=SessionSettings(),
            known_secrets=("VALOR-MAESTRO-TRAMPA-SESION",),
        )
        with pytest.raises(InvalidTurnError):
            await service.append_turn(
                "s1", "user", "apunta VALOR-MAESTRO-TRAMPA-SESION", at=NOW
            )
        with pytest.raises(InvalidTurnError):
            await service.append_turn(
                "s1", "user", "mi api_key=sk-TRAMPAsesion123456", at=NOW
            )


class TestPersistence:
    async def test_state_survives_database_restart(self, tmp_path: Path) -> None:
        db_file = tmp_path / "asuna.db"
        first = Database(db_file)
        await apply_migrations(first)
        service = SessionService(SessionStateRepo(first))
        await service.append_turn("s1", "user", "antes del reinicio", at=NOW)
        await service.append_turn(
            "s1", "assistant", "aquí sigo", at=NOW + timedelta(seconds=1)
        )
        await service.update_summary(
            "s1", "resumen previo", at=NOW + timedelta(seconds=2)
        )
        before = await service.load("s1")
        await first.close()

        second = Database(db_file)
        try:
            restored_service = SessionService(SessionStateRepo(second))
            after = await restored_service.load("s1")
            assert after == before
        finally:
            await second.close()

    async def test_corrupt_storage_is_a_domain_error(self, db: Database) -> None:
        await db.execute(
            "INSERT INTO session_state"
            " (session_id, summary, recent_turns, language, updated_at)"
            " VALUES (?, ?, ?, ?, ?)",
            ("rota", "", "esto no es json", "es", "2026-07-19T12:00:00+00:00"),
        )
        with pytest.raises(CorruptSessionError, match="rota"):
            await make_service(db).load("rota")

    async def test_wrong_shape_turns_are_a_domain_error(
        self, db: Database
    ) -> None:
        await db.execute(
            "INSERT INTO session_state"
            " (session_id, summary, recent_turns, language, updated_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (
                "deforme",
                "",
                '[{"rol_equivocado": "user"}]',
                "es",
                "2026-07-19T12:00:00+00:00",
            ),
        )
        with pytest.raises(CorruptSessionError, match="deforme"):
            await make_service(db).load("deforme")


class TestLimitsAndOrder:
    async def test_only_recent_turns_kept(self, db: Database) -> None:
        service = make_service(db, max_recent_turns=4)
        for i in range(6):
            await service.append_turn(
                "s1", "user", f"turno {i}", at=NOW + timedelta(minutes=i)
            )
        snapshot = await service.load("s1")
        assert [t.content for t in snapshot.turns] == [
            "turno 2",
            "turno 3",
            "turno 4",
            "turno 5",
        ]

    async def test_max_recent_turns_must_be_even_and_at_least_two(self) -> None:
        from pydantic import ValidationError

        with pytest.raises(ValidationError, match="par"):
            SessionSettings(max_recent_turns=3)
        with pytest.raises(ValidationError):
            SessionSettings(max_recent_turns=0)
        assert SessionSettings(max_recent_turns=2).max_recent_turns == 2

    async def test_truncation_never_leaves_incomplete_exchanges(
        self, db: Database
    ) -> None:
        service = make_service(db, max_recent_turns=4)
        for i in range(5):
            await service.append_exchange(
                "s1", f"p{i}", f"r{i}", at=NOW + timedelta(seconds=i)
            )
        snapshot = await service.load("s1")
        assert [t.content for t in snapshot.turns] == ["p3", "r3", "p4", "r4"]
        assert snapshot.turns[0].role == "user"

    async def test_repo_trim_drops_orphan_assistant_at_head(
        self, db: Database
    ) -> None:
        # Nivel repo: un recorte que caería a mitad de un intercambio
        # descarta también al assistant huérfano.
        repo = SessionStateRepo(db)
        turns = [
            {"role": "user", "content": "u1", "at": "2026-07-19T12:00:00+00:00"},
            {"role": "assistant", "content": "a1", "at": "2026-07-19T12:00:00+00:00"},
            {"role": "user", "content": "u2", "at": "2026-07-19T12:00:01+00:00"},
            {"role": "assistant", "content": "a2", "at": "2026-07-19T12:00:01+00:00"},
        ]
        row = await repo.append_turns("s1", turns, max_recent=3, updated_at=NOW)
        assert [t["content"] for t in row.recent_turns] == ["u2", "a2"]

    async def test_deterministic_chronological_order(self, db: Database) -> None:
        service = make_service(db)
        for i in range(4):
            await service.append_turn(
                "s1",
                "user" if i % 2 == 0 else "assistant",
                f"t{i}",
                at=NOW + timedelta(seconds=i),
            )
        snapshot = await service.load("s1")
        contents = [t.content for t in snapshot.turns]
        assert contents == sorted(contents)

    async def test_concurrent_appends_lose_nothing(self, db: Database) -> None:
        service = make_service(db, max_recent_turns=50)
        await asyncio.gather(
            *(
                service.append_turn(
                    "s1", "user", f"concurrente {i}", at=NOW + timedelta(seconds=i)
                )
                for i in range(10)
            )
        )
        snapshot = await service.load("s1")
        assert len(snapshot.turns) == 10
        assert {t.content for t in snapshot.turns} == {
            f"concurrente {i}" for i in range(10)
        }

    async def test_lock_released_after_error(self, db: Database) -> None:
        service = make_service(db)
        with pytest.raises(InvalidTurnError):
            await service.append_turn("s1", "user", "  ", at=NOW)
        snapshot = await service.append_turn("s1", "user", "sigo viva", at=NOW)
        assert len(snapshot.turns) == 1


class TestExchangeAtomicity:
    async def test_exchange_stores_user_then_assistant(
        self, db: Database
    ) -> None:
        service = make_service(db)
        snapshot = await service.append_exchange(
            "s1", "pregunta del usuario", "respuesta de ASUNA", at=NOW
        )
        assert [t.role for t in snapshot.turns] == ["user", "assistant"]
        assert snapshot.turns[0].content == "pregunta del usuario"
        assert snapshot.turns[1].content == "respuesta de ASUNA"

    async def test_two_service_instances_lose_nothing(
        self, db: Database
    ) -> None:
        repo = SessionStateRepo(db)
        settings = SessionSettings(max_recent_turns=100)
        service_a = SessionService(repo, session=settings)
        service_b = SessionService(SessionStateRepo(db), session=settings)
        await asyncio.gather(
            *(
                service.append_exchange(
                    "compartida",
                    f"pregunta {tag}{i}",
                    f"respuesta {tag}{i}",
                    at=NOW + timedelta(seconds=i),
                )
                for tag, service in (("a", service_a), ("b", service_b))
                for i in range(5)
            )
        )
        snapshot = await service_a.load("compartida")
        assert len(snapshot.turns) == 20  # 10 intercambios completos
        contents = [t.content for t in snapshot.turns]
        for tag in ("a", "b"):
            for i in range(5):
                assert f"pregunta {tag}{i}" in contents
                assert f"respuesta {tag}{i}" in contents

    async def test_every_user_is_followed_by_its_assistant(
        self, db: Database
    ) -> None:
        service = make_service(db, max_recent_turns=100)
        await asyncio.gather(
            *(
                service.append_exchange(
                    "s1", f"p{i}", f"r{i}", at=NOW + timedelta(seconds=i)
                )
                for i in range(8)
            )
        )
        snapshot = await service.load("s1")
        assert len(snapshot.turns) == 16
        for index in range(0, len(snapshot.turns), 2):
            user, assistant = snapshot.turns[index], snapshot.turns[index + 1]
            assert user.role == "user" and assistant.role == "assistant"
            assert assistant.content == "r" + user.content[1:]

    async def test_exception_never_persists_half_an_exchange(
        self, db: Database
    ) -> None:
        service = make_service(db)
        with pytest.raises(InvalidTurnError):
            await service.append_exchange("s1", "pregunta válida", "  ", at=NOW)
        with pytest.raises(InvalidTurnError):
            await service.append_exchange("s1", "  ", "respuesta válida", at=NOW)
        snapshot = await service.load("s1")
        assert snapshot.turns == ()


class TestPersistenceFailures:
    async def test_operational_error_becomes_typed_persistence_error(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import sqlite3

        from asuna.core.session import SessionPersistenceError

        service = make_service(db)

        async def broken(self, *args, **kwargs):  # noqa: ANN001
            raise sqlite3.OperationalError("disk I/O error")

        monkeypatch.setattr(SessionStateRepo, "append_turns", broken)
        with pytest.raises(SessionPersistenceError) as excinfo:
            await service.append_exchange(
                "s1", "CONTENIDO-TRAMPA-USER", "CONTENIDO-TRAMPA-ASSISTANT", at=NOW
            )
        message = str(excinfo.value)
        assert "OperationalError" in message
        assert "CONTENIDO-TRAMPA-USER" not in message
        assert "CONTENIDO-TRAMPA-ASSISTANT" not in message

    async def test_invalid_and_corrupt_errors_are_not_masked(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from asuna.core.session import SessionPersistenceError

        service = make_service(db)
        # InvalidTurnError se lanza antes de tocar el repo.
        with pytest.raises(InvalidTurnError):
            await service.append_exchange("s1", "  ", "respuesta", at=NOW)

        async def corrupt(self, *args, **kwargs):  # noqa: ANN001
            raise ValueError("recent_turns almacenado no es una lista JSON")

        monkeypatch.setattr(SessionStateRepo, "append_turns", corrupt)
        with pytest.raises(CorruptSessionError):
            await service.append_exchange("s1", "pregunta", "respuesta", at=NOW)
        # Y jamás como SessionPersistenceError.
        with pytest.raises(SessionError) as excinfo:
            await service.append_exchange("s1", "pregunta", "respuesta", at=NOW)
        assert not isinstance(excinfo.value, SessionPersistenceError)

    async def test_arbitrary_runtime_error_propagates_intact(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from asuna.core.session import SessionPersistenceError

        service = make_service(db)

        async def buggy(self, *args, **kwargs):  # noqa: ANN001
            raise RuntimeError("PROGRAMMING_BUG_SENTINEL")

        monkeypatch.setattr(SessionStateRepo, "append_turns", buggy)
        with pytest.raises(RuntimeError, match="PROGRAMMING_BUG_SENTINEL") as excinfo:
            await service.append_exchange("s1", "pregunta", "respuesta", at=NOW)
        assert not isinstance(excinfo.value, SessionPersistenceError)

    async def test_database_closed_error_is_converted(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from asuna.core.session import SessionPersistenceError
        from asuna.storage.db import DatabaseClosedError

        service = make_service(db)

        async def closed(self, *args, **kwargs):  # noqa: ANN001
            raise DatabaseClosedError("La base de datos ya está cerrada.")

        monkeypatch.setattr(SessionStateRepo, "append_turns", closed)
        with pytest.raises(SessionPersistenceError, match="DatabaseClosedError"):
            await service.append_exchange("s1", "pregunta", "respuesta", at=NOW)

    async def test_cancellation_is_never_converted(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        service = make_service(db)

        async def cancelled(self, *args, **kwargs):  # noqa: ANN001
            raise asyncio.CancelledError()

        monkeypatch.setattr(SessionStateRepo, "append_turns", cancelled)
        with pytest.raises(asyncio.CancelledError):
            await service.append_exchange("s1", "pregunta", "respuesta", at=NOW)


class TestPersonaIndependence:
    def test_session_module_does_not_depend_on_persona_package(self) -> None:
        import inspect

        import asuna.core.session as session_module

        source = inspect.getsource(session_module)
        assert "asuna.persona" not in source
        assert "Persona de ASUNA" not in source  # ni el marcador de contenido


class TestSummaryAndClear:
    async def test_summary_optional_update_and_clear_text(
        self, db: Database
    ) -> None:
        service = make_service(db)
        await service.append_turn("s1", "user", "hola", at=NOW)
        with_summary = await service.update_summary(
            "s1", "el usuario saludó", at=NOW + timedelta(seconds=1)
        )
        assert with_summary.summary == "el usuario saludó"
        assert len(with_summary.turns) == 1
        cleared = await service.update_summary(
            "s1", "", at=NOW + timedelta(seconds=2)
        )
        assert cleared.summary == ""

    async def test_concurrent_summary_does_not_erase_turns(
        self, db: Database
    ) -> None:
        # Dos instancias: una anexa intercambios mientras la otra actualiza
        # el resumen. Nada se pierde porque el resumen no reescribe turnos.
        settings = SessionSettings(max_recent_turns=50)
        appender = SessionService(SessionStateRepo(db), session=settings)
        summarizer = SessionService(SessionStateRepo(db), session=settings)
        await asyncio.gather(
            *(
                appender.append_exchange(
                    "s1", f"p{i}", f"r{i}", at=NOW + timedelta(seconds=i)
                )
                for i in range(5)
            ),
            *(
                summarizer.update_summary(
                    "s1", f"resumen {i}", at=NOW + timedelta(seconds=i)
                )
                for i in range(5)
            ),
        )
        snapshot = await appender.load("s1")
        assert len(snapshot.turns) == 10  # 5 intercambios completos
        assert snapshot.summary.startswith("resumen")

    async def test_oversized_summary_rejected(self, db: Database) -> None:
        service = make_service(db, max_summary_chars=30)
        with pytest.raises(InvalidTurnError, match="excede"):
            await service.update_summary("s1", "x" * 31, at=NOW)

    async def test_explicit_clear(self, db: Database) -> None:
        service = make_service(db)
        await service.append_turn("s1", "user", "algo", at=NOW)
        assert await service.clear("s1") is True
        assert await service.clear("s1") is False
        fresh = await service.load("s1")
        assert fresh.turns == () and fresh.summary == ""


class TestPrivacy:
    async def test_turn_and_summary_content_never_logged(
        self, db: Database, caplog: pytest.LogCaptureFixture
    ) -> None:
        service = make_service(db)
        with caplog.at_level(logging.DEBUG):
            await service.append_turn(
                "s1", "user", "TURNO-PRIVADO-TRAMPA del usuario", at=NOW
            )
            await service.update_summary(
                "s1", "RESUMEN-PRIVADO-TRAMPA", at=NOW
            )
            await service.clear("s1")
        assert "TURNO-PRIVADO-TRAMPA" not in caplog.text
        assert "RESUMEN-PRIVADO-TRAMPA" not in caplog.text
        assert "s1" in caplog.text
