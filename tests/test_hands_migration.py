"""Migración 0026: tablas de Manos y dominio 'hands' en la reserva global."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from asuna.storage.db import Database
from asuna.storage.migrations_runner import apply_migrations, discover_migrations
from asuna.storage.repos.proposal_reservations import ProposalReservationsRepo

NOW = datetime(2026, 9, 22, 12, 0, tzinfo=timezone.utc)


async def test_fresh_database_has_hands_tables_and_hands_domain(tmp_path):
    db = Database(tmp_path / "a.db")
    try:
        await apply_migrations(db)
        tables = {r["name"] for r in await db.fetch_all("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"hands_tasks", "hands_steps", "hands_used_ids"} <= tables
        repo = ProposalReservationsRepo(db)
        ok = await repo.reserve("max", "s1", "hands", "t1", NOW, NOW + timedelta(minutes=10), lambda conn: None)
        assert ok and await repo.active_domain("max", "s1", NOW) == "hands"
        with pytest.raises(sqlite3.IntegrityError):
            await repo.reserve("max", "s2", "otro", "t2", NOW, NOW + timedelta(minutes=10), lambda conn: None)
    finally:
        await db.close()


async def test_rebuild_keeps_existing_reservations(tmp_path):
    """Sobre una base anterior a 0026 con una reserva viva de memoria."""
    path = tmp_path / "old.db"
    db = Database(path)
    try:
        await apply_migrations(db)
    finally:
        await db.close()
    # Retrocede el registro de 0026 simulando una base previa con datos.
    raw = sqlite3.connect(path)
    raw.executescript("""
        DROP TABLE hands_steps; DROP TABLE hands_tasks; DROP TABLE hands_used_ids;
        DELETE FROM schema_migrations WHERE name = '0026_hands_tasks.sql';
    """)
    raw.execute("INSERT INTO proposal_reservations VALUES ('r1','max','s9','memory','p1',?,?)",
                (NOW.isoformat(), (NOW + timedelta(minutes=5)).isoformat()))
    raw.commit()
    raw.close()
    db = Database(path)
    try:
        await apply_migrations(db)
        rows = await db.fetch_all("SELECT reservation_id, domain FROM proposal_reservations")
        assert [(r["reservation_id"], r["domain"]) for r in rows] == [("r1", "memory")]
        index = await db.fetch_all("SELECT name FROM sqlite_master WHERE type='index' "
                                   "AND name='idx_proposal_reservations_owner_session'")
        assert index
    finally:
        await db.close()


def test_migration_is_numbered_last():
    from pathlib import Path

    import asuna.storage as storage

    names = [m.name for m in discover_migrations(Path(storage.__file__).parent / "migrations")]
    assert names[-1] == "0026_hands_tasks.sql"
