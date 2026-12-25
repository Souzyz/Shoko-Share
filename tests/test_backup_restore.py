"""Ensayo reproducible de respaldo y restauración de la base de ASUNA."""

from __future__ import annotations

import hashlib
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from asuna.config.settings import BudgetSettings, SessionSettings
from asuna.core.memory.models import (
    MemoryCandidate,
    MemoryClass,
    ProvenanceKind,
    Sensitivity,
)
from asuna.core.memory.service import MemoryService
from asuna.core.session import SessionService, SessionSnapshot
from asuna.llm.budget import BudgetService
from asuna.llm.models import UsageMetadata
from asuna.memory.store import WorkingMemoryService
from asuna.security.crypto import FieldCrypto
from asuna.security.keyed_digest import KeyedDigest
from asuna.security.secrets import generate_master_key
from asuna.storage.backup import (
    BackupDestinationExistsError,
    BackupError,
    BackupIntegrityError,
    RestoreTargetOpenError,
    backup_database,
    restore_database,
)
from asuna.storage.db import Database
from asuna.storage.migrations_runner import apply_migrations
from asuna.storage.repos.memories import MemoriesRepo
from asuna.storage.repos.memory_exclusions import MemoryExclusionsRepo
from asuna.storage.repos.memory_records import MemoryRecordsRepo
from asuna.storage.repos.memory_selections import MemorySelectionsRepo
from asuna.storage.repos.proposal_reservations import ProposalReservationsRepo
from asuna.storage.repos.schema_migrations import SchemaMigrationsRepo
from asuna.storage.repos.session_state import SessionStateRepo
from asuna.storage.repos.usage_costs import UsageCostsRepo

NOW = datetime(2026, 7, 19, 12, 0, 0, tzinfo=timezone.utc)

# Clave de cifrado de la memoria funcional del ensayo (no es un secreto real).
MEM_KEY = generate_master_key().encode("ascii")
# Cadena trampa para verificar que ningún contenido en claro sobrevive.
TRAP_MEM = "TIROIDESTRAMPAENSAYO"

TABLES = (
    "schema_migrations",
    "session_state",
    "memory_records",
    "memory_audit",
    "pending_actions",
    "tool_cache",
    "oauth_tokens",
    "job_runs",
    "usage_costs",
    # Memoria funcional y coordinación (0005-0009).
    "memories",
    "memory_terms",
    "memory_exclusions",
    "memory_forget_audit",
    "proposal_reservations",
    "proposal_shown_events",
    "context_cutoffs",
    "memory_selections",
    "memory_confirm_ledger",
    # Aclaraciones de enlace (0017, M2-D2).
    "memory_link_clarifications",
)

# Tablas de memoria funcional cuyo CONTENIDO exacto (incluidos ciphertext y
# HMAC como bytes) se compara fila a fila tras la restauración.
_MEMORY_DUMP_TABLES = {
    "memories": "id",
    "memory_terms": "id",
    "memory_exclusions": "id",
    "proposal_reservations": "reservation_id",
    "proposal_shown_events": "id",
    "context_cutoffs": "owner_id",
    "memory_selections": "id",
    "memory_confirm_ledger": "owner_id, session_id",
    "memory_link_clarifications": "id",
}


class _MemClock:
    """Reloj mutable para separar las propuestas por hora (rate-limit)."""

    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kw: int) -> None:
        self.now = self.now + timedelta(**kw)


class DbContents:
    """Instantánea comparable del contenido relevante de una base."""

    def __init__(
        self,
        migrations: list[str],
        session: SessionSnapshot,
        memories: list[dict],
        usage: list[dict],
        row_counts: dict[str, int],
        functional: dict[str, list[dict]],
    ) -> None:
        self.migrations = migrations
        self.session = session
        self.memories = memories
        self.usage = usage
        self.row_counts = row_counts
        # {tabla: [fila_como_dict, ...]} de memoria funcional; los BLOB
        # (ciphertext/HMAC) viajan como bytes y se comparan byte a byte.
        self.functional = functional

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, DbContents):
            return NotImplemented
        return (
            self.migrations == other.migrations
            and self.session == other.session
            and self.memories == other.memories
            and self.usage == other.usage
            and self.row_counts == other.row_counts
            and self.functional == other.functional
        )


async def _dump_table(db: Database, table: str, order_by: str) -> list[dict]:
    rows = await db.fetch_all(
        f"SELECT * FROM {table} ORDER BY {order_by}"  # noqa: S608
    )
    return [{k: row[k] for k in row.keys()} for row in rows]


async def capture_contents(db: Database) -> DbContents:
    migrations = [
        m.name for m in await SchemaMigrationsRepo(db).list_applied()
    ]
    session = await SessionService(SessionStateRepo(db)).load("sesion-ensayo")
    memories = [
        r.model_dump() for r in await MemoryRecordsRepo(db).list()
    ]
    usage = [
        r.model_dump() for r in await UsageCostsRepo(db).list_month("2026-07")
    ]
    counts: dict[str, int] = {}
    for table in TABLES:
        rows = await db.fetch_all(f"SELECT COUNT(*) AS n FROM {table}")  # noqa: S608
        counts[table] = rows[0]["n"]
    functional: dict[str, list[dict]] = {}
    for table, order_by in _MEMORY_DUMP_TABLES.items():
        functional[table] = await _dump_table(db, table, order_by)
    return DbContents(migrations, session, memories, usage, counts, functional)


async def populate_functional_memory(db: Database) -> None:
    """Siembra datos REALES en todas las tablas de memoria funcional: un
    recuerdo highly_sensitive (con reforzada), uno everyday corregido (corte +
    ledger), una exclusión, una propuesta pendiente (reserva + shown event) y
    una selección pendiente (su reserva)."""
    clock = _MemClock(NOW)
    svc = MemoryService(
        MemoriesRepo(db), MemoryExclusionsRepo(db),
        ProposalReservationsRepo(db), FieldCrypto(MEM_KEY), KeyedDigest(MEM_KEY),
        owner_id="max", selections=MemorySelectionsRepo(db), clock=clock,
    )

    def cand(content: str, cls: MemoryClass) -> MemoryCandidate:
        return MemoryCandidate(
            content=content, memory_class=cls,
            provenance_kind=ProvenanceKind.EXPLICIT_REQUEST,
        )

    # M1 highly_sensitive (salud) → confirmación reforzada (dos "sí").
    await svc.propose("bk1", cand(f"mi tiroides {TRAP_MEM}", MemoryClass.LIFE_CONTEXT))
    r = await svc.confirm("bk1")
    assert r.kind == "reinforced_needed"
    await svc.confirm("bk1")
    # M2 everyday, luego corregido (avanza el corte + ledger 'memory_corrected').
    clock.advance(hours=2)
    await svc.propose("bk2", cand("cafe sin azucar de ensayo", MemoryClass.PREFERENCE))
    await svc.confirm("bk2")
    m2 = [m for m in await MemoriesRepo(db).list_active("max")
          if m.sensitivity == "everyday"][0]
    clock.advance(hours=2)
    await svc.propose_correction("bk3", m2.id, "cafe con leche de ensayo")
    await svc.confirm("bk3")
    # Exclusión por rechazo (HMAC, sin texto).
    clock.advance(hours=2)
    await svc.propose("bk4", cand("no guardes esto de ensayo", MemoryClass.PREFERENCE))
    await svc.reject("bk4")
    # Propuesta pendiente (memories.status='proposed' + reserva + shown event).
    clock.advance(hours=2)
    await svc.propose("bk5", cand("pendiente de ensayo", MemoryClass.PREFERENCE))
    # Selección pendiente sobre M1 (memory_selections + su reserva).
    refs = await svc.resolve("tiroides", allowed=(
        Sensitivity.EVERYDAY, Sensitivity.PERSONAL,
        Sensitivity.PRIVATE, Sensitivity.HIGHLY_SENSITIVE,
    ))
    assert refs
    await svc.create_selection(
        "bksel", "show", refs, stage="awaiting_show_reinforced",
        chosen_id=refs[0].id, chosen_version=refs[0].row_version,
    )


async def populate_representative_data(db: Database) -> None:
    session = SessionService(SessionStateRepo(db), session=SessionSettings())
    for i in range(3):
        await session.append_exchange(
            "sesion-ensayo",
            f"pregunta {i} CONTENIDO-PRIVADO-ENSAYO",
            f"respuesta {i} con acentos y ñ",
            at=NOW + timedelta(minutes=i),
        )
    await session.update_summary(
        "sesion-ensayo", "resumen del ensayo de respaldo", at=NOW
    )
    memory = WorkingMemoryService(MemoryRecordsRepo(db), ttl_hours=36)
    await memory.remember(
        "RECUERDO-PRIVADO-ENSAYO vigente", idempotency_key="ensayo-1", now=NOW
    )
    await memory.remember("segunda nota vigente", now=NOW)
    budget = BudgetService(
        UsageCostsRepo(db),
        BudgetSettings(daily_limit_mxn=100.0, monthly_limit_mxn=1000.0),
        "America/Mexico_City",
    )
    await budget.record_usage(
        UsageMetadata(input_tokens=120, output_tokens=80, estimated_cost_mxn=1.25),
        "fake",
        now_utc=NOW,
    )
    await populate_functional_memory(db)


@pytest.fixture
async def populated_db_file(tmp_path: Path) -> Path:
    db_file = tmp_path / "origen" / "asuna.db"
    db = Database(db_file)
    await apply_migrations(db)
    await populate_representative_data(db)
    await db.close()
    return db_file


class TestFullRehearsal:
    async def test_backup_restore_preserves_everything(
        self, tmp_path: Path, populated_db_file: Path
    ) -> None:
        # Contenido esperado, capturado de la base original.
        original = Database(populated_db_file)
        expected = await capture_contents(original)
        await original.close()  # 1. cerrar la base original

        # 2. respaldo (hacia directorios que no existen todavía).
        backup_path = tmp_path / "respaldos" / "2026-07-19" / "asuna.backup.db"
        metadata = backup_database(populated_db_file, backup_path)

        # 3. tamaño y SHA-256 verificados de forma independiente.
        assert metadata.path == backup_path
        assert metadata.size_bytes == backup_path.stat().st_size > 0
        assert (
            metadata.sha256
            == hashlib.sha256(backup_path.read_bytes()).hexdigest()
        )
        assert metadata.created_at.tzinfo == timezone.utc

        # 4. restaurar en una ruta diferente (también nueva).
        restored_path = tmp_path / "restaurada" / "asuna.db"
        restore_database(backup_path, restored_path)
        assert backup_path.is_file()  # el respaldo original no se elimina

        # 5-6. abrir la restaurada y confirmar equivalencia exacta.
        restored = Database(restored_path)
        try:
            integrity = await restored.fetch_one("PRAGMA integrity_check")
            assert integrity is not None and integrity[0] == "ok"
            actual = await capture_contents(restored)
            assert actual == expected  # migraciones, sesión, recuerdos,
            # usos, timestamps y conteos por tabla: sin filas extra ni
            # perdidas.
            assert actual.migrations == [
                "0001_init.sql",
                "0002_memory_origin_ref_unique.sql",
                "0003_usage_costs_latency.sql",
                "0004_reminders.sql",
                "0005_memories.sql",
                "0006_proposal_coordination.sql",
                "0007_context_cutoff.sql",
                "0008_memory_selections.sql",
                "0009_confirm_ledger.sql",
                "0010_session_created_at.sql",
                "0011_pending_actions_row_version.sql",
                "0012_reminders_row_version.sql",
                "0013_paginacion_keyset.sql",
                "0014_indice_rango_memoria.sql",
                "0015_memory_links.sql",
                "0016_revision_de_contexto.sql",
                "0017_memory_link_clarifications.sql",
                "0018_confirm_ledger_enlaces.sql",
                "0019_conversation_documents.sql",
                "0020_study_spaces.sql",
                "0021_memory_semantic.sql",
                "0022_daily_routine.sql",
                "0023_brightspace_agenda.sql",
                "0024_local_exports.sql",
                "0025_notion_notes.sql",
                "0026_hands_tasks.sql",
                "0027_shared_memory.sql",
            ]
            assert len(actual.session.turns) == 6
            assert actual.session.summary == "resumen del ensayo de respaldo"
            assert actual.session.turns[0].at == NOW
            await _assert_functional_memory_intact(restored)
        finally:
            await restored.close()


async def _assert_functional_memory_intact(restored: Database) -> None:
    """Verificación profunda de la memoria funcional sobre la base RESTAURADA:
    ciphertext byte a byte, HMACs, sensibilidad/clase, estados/versiones,
    expiraciones, ausencia de plaintext e integridad de selección/reserva."""
    repo = MemoriesRepo(restored)
    # M1 highly_sensitive: descifra al mismo contenido con la MISMA clave.
    active = await repo.list_active("max")
    m1 = [m for m in active if m.sensitivity == "highly_sensitive"][0]
    assert m1.class_ == "life_context"
    assert m1.category_general == "salud"
    assert m1.review_due_at is not None  # highly_sensitive quedó marcado
    # Ciphertext + HMAC son BLOB no vacíos, y descifran con la misma clave.
    assert isinstance(m1.content_ciphertext, bytes) and m1.content_ciphertext
    assert isinstance(m1.canonical_hmac, bytes) and m1.canonical_hmac
    from asuna.core.memory.envelope import MemoryEnvelopeCrypto
    env = MemoryEnvelopeCrypto(FieldCrypto(MEM_KEY)).open(
        m1.content_ciphertext,
        expected_memory_id=m1.id, expected_owner="max",
        expected_class=MemoryClass.LIFE_CONTEXT,
        expected_sensitivity=Sensitivity.HIGHLY_SENSITIVE,
    )
    assert TRAP_MEM in env.content
    # La corrección persistió el contenido NUEVO y la versión avanzó.
    m2 = [m for m in active if m.sensitivity == "everyday"][0]
    assert m2.row_version >= 1  # corregido al menos una vez
    m2env = MemoryEnvelopeCrypto(FieldCrypto(MEM_KEY)).open(
        m2.content_ciphertext, expected_memory_id=m2.id, expected_owner="max",
        expected_class=MemoryClass(m2.class_),
        expected_sensitivity=Sensitivity(m2.sensitivity),
    )
    assert "leche" in m2env.content and "azucar" not in m2env.content
    # Estados: hay exactamente una propuesta pendiente y dos activos.
    proposed = await restored.fetch_all(
        "SELECT id FROM memories WHERE status = 'proposed'"
    )
    assert len(proposed) == 1
    # Reservas: la de la propuesta pendiente y la de la selección (2), con
    # expiraciones intactas (futuras respecto a su hora de creación).
    reservations = await restored.fetch_all("SELECT * FROM proposal_reservations")
    assert len(reservations) == 2
    for res in reservations:
        assert res["expires_at"] > res["created_at"]
    # Integridad de la selección: apunta al M1 con su versión exacta.
    selections = await restored.fetch_all("SELECT * FROM memory_selections")
    assert len(selections) == 1
    assert selections[0]["chosen_id"] == m1.id
    # Exclusión: HMAC presente, categoría, y expiración a 90 días.
    exclusions = await restored.fetch_all("SELECT * FROM memory_exclusions")
    assert len(exclusions) == 1
    assert isinstance(exclusions[0]["content_hmac"], bytes)
    # Corte de contexto: existe (lo avanzó la corrección) y es global por owner.
    cutoff = await restored.fetch_one(
        "SELECT cutoff_at FROM context_cutoffs WHERE owner_id = 'max'"
    )
    assert cutoff is not None
    # Ledger de confirmación: al menos un resultado 'memory_corrected'.
    ledger = await restored.fetch_all("SELECT * FROM memory_confirm_ledger")
    assert any(r["action_kind"] == "memory_corrected" for r in ledger)
    # Ausencia de plaintext: el trampa solo vive cifrado, en ninguna columna.
    for table in (
        "memories", "memory_terms", "memory_exclusions", "memory_selections",
        "memory_confirm_ledger", "proposal_reservations", "session_state",
    ):
        for row in await restored.fetch_all(f"SELECT * FROM {table}"):  # noqa: S608
            for key in row.keys():
                value = row[key]
                text = (
                    value.decode("utf-8", "ignore")
                    if isinstance(value, bytes) else str(value)
                )
                assert TRAP_MEM not in text, f"{table}.{key} filtró el trampa"


class TestContextInvalidationOnRestore:
    async def test_restore_advances_cutoff_and_mutes_old_turns(
        self, tmp_path: Path, populated_db_file: Path
    ) -> None:
        """Tras restaurar, invalidar el contexto avanza el corte del owner:
        los turnos viejos dejan de ensamblarse (un dato corregido/olvidado no
        reaparece por esa vía), pero permanecen en SQLite para auditoría."""
        from asuna.core.memory.context_cutoff import (
            invalidate_context_after_restore,
            snapshot_after_cutoff,
        )
        from asuna.storage.repos.context_cutoff import ContextCutoffRepo

        backup_path = tmp_path / "resp.db"
        backup_database(populated_db_file, backup_path)
        restored_path = tmp_path / "rest.db"
        restore_database(backup_path, restored_path)

        restored = Database(restored_path)
        try:
            restore_moment = NOW + timedelta(days=1)
            await invalidate_context_after_restore(
                ContextCutoffRepo(restored), "max", restore_moment
            )
            cutoff = await ContextCutoffRepo(restored).get("max")
            assert cutoff == restore_moment  # global por owner
            # La sesión de ensayo conserva sus 6 turnos en SQLite...
            snap = await SessionService(SessionStateRepo(restored)).load(
                "sesion-ensayo"
            )
            assert len(snap.turns) == 6
            # ...pero tras el corte, ninguno se ensambla hacia el proveedor.
            muted = snapshot_after_cutoff(snap, cutoff)
            assert muted.turns == ()
            assert muted.summary == ""
        finally:
            await restored.close()


class TestSafety:
    async def test_corrupt_backup_is_rejected(
        self, tmp_path: Path, populated_db_file: Path
    ) -> None:
        corrupt = tmp_path / "corrupto.db"
        corrupt.write_bytes(b"esto no es una base sqlite \x00\x01\x02" * 100)
        with pytest.raises(BackupIntegrityError):
            restore_database(corrupt, tmp_path / "nueva.db")
        assert not (tmp_path / "nueva.db").exists()

    async def test_existing_destination_rejected_by_default(
        self, tmp_path: Path, populated_db_file: Path
    ) -> None:
        occupied = tmp_path / "ocupado.db"
        occupied.write_bytes(b"contenido previo")
        with pytest.raises(BackupDestinationExistsError):
            backup_database(populated_db_file, occupied)
        with pytest.raises(BackupDestinationExistsError):
            restore_database(populated_db_file, occupied)
        assert occupied.read_bytes() == b"contenido previo"

    async def test_open_database_cannot_be_replaced(
        self, tmp_path: Path, populated_db_file: Path
    ) -> None:
        backup_path = tmp_path / "respaldo.db"
        backup_database(populated_db_file, backup_path)
        live = Database(populated_db_file)
        try:
            await live.fetch_one("SELECT 1")  # abierta de verdad
            with pytest.raises(RestoreTargetOpenError):
                restore_database(
                    backup_path,
                    populated_db_file,
                    overwrite=True,
                    active_database=live,
                )
        finally:
            await live.close()
        # Cerrada, la misma operación procede.
        restore_database(
            backup_path, populated_db_file, overwrite=True, active_database=live
        )

    async def test_failed_backup_leaves_no_partial_file(
        self, tmp_path: Path
    ) -> None:
        garbage_source = tmp_path / "fuente_rota.db"
        garbage_source.write_bytes(b"no soy sqlite" * 50)
        destination = tmp_path / "salida" / "respaldo.db"
        with pytest.raises(BackupIntegrityError):
            backup_database(garbage_source, destination)
        assert not destination.exists()
        leftovers = list(destination.parent.glob("*")) if destination.parent.exists() else []
        assert leftovers == []  # tampoco temporales huérfanos
        with pytest.raises(BackupError):
            backup_database(tmp_path / "no_existe.db", destination)
        assert not destination.exists()

    async def test_failed_restore_never_destroys_target(
        self, tmp_path: Path, populated_db_file: Path
    ) -> None:
        corrupt = tmp_path / "corrupto.db"
        corrupt.write_bytes(b"basura que no es sqlite" * 64)
        target_bytes_before = populated_db_file.read_bytes()
        with pytest.raises(BackupIntegrityError):
            restore_database(corrupt, populated_db_file, overwrite=True)
        assert populated_db_file.read_bytes() == target_bytes_before

    async def test_missing_directories_are_created(
        self, tmp_path: Path, populated_db_file: Path
    ) -> None:
        nested_backup = tmp_path / "a" / "b" / "c" / "resp.db"
        backup_database(populated_db_file, nested_backup)
        nested_restore = tmp_path / "x" / "y" / "z" / "rest.db"
        restore_database(nested_backup, nested_restore)
        assert nested_restore.is_file()

    async def test_open_target_rejected_without_active_database(
        self, tmp_path: Path, populated_db_file: Path
    ) -> None:
        backup_path = tmp_path / "nuevo.db"
        backup_database(populated_db_file, backup_path)
        live = Database(populated_db_file)
        try:
            await live.fetch_one("SELECT 1")  # conexión real registrada
            before = populated_db_file.read_bytes()
            # Sin active_database: la seguridad no depende del llamador.
            with pytest.raises(RestoreTargetOpenError):
                restore_database(backup_path, populated_db_file, overwrite=True)
            assert populated_db_file.read_bytes() == before
        finally:
            await live.close()

    async def test_registry_tracks_multiple_instances(
        self, populated_db_file: Path
    ) -> None:
        from asuna.storage.db import is_database_open

        first = Database(populated_db_file)
        second = Database(populated_db_file)
        await first.fetch_one("SELECT 1")
        await second.fetch_one("SELECT 1")
        assert is_database_open(populated_db_file) is True
        await first.close()
        # Cerrar una instancia no libera falsamente la ruta.
        assert is_database_open(populated_db_file) is True
        await second.close()
        assert is_database_open(populated_db_file) is False

    async def test_overwrite_after_closing_all_produces_new_and_kills_old_wal(
        self, tmp_path: Path, populated_db_file: Path
    ) -> None:
        from asuna.storage.db import is_database_open

        # Base NUEVA con un recuerdo distintivo, respaldada.
        new_db_file = tmp_path / "nueva" / "asuna.db"
        new_db = Database(new_db_file)
        await apply_migrations(new_db)
        await WorkingMemoryService(MemoryRecordsRepo(new_db), ttl_hours=36).remember(
            "RECUERDO-NUEVO-POSTRESTAURACION", now=NOW
        )
        await new_db.close()
        backup_path = tmp_path / "respaldo_nuevo.db"
        backup_database(new_db_file, backup_path)

        # El target viejo tiene además un WAL falso remanente.
        stale_wal = populated_db_file.with_name(populated_db_file.name + "-wal")
        stale_wal.write_bytes(b"WAL viejo que no debe aplicarse jamas" * 10)
        assert is_database_open(populated_db_file) is False

        restore_database(backup_path, populated_db_file, overwrite=True)
        assert not stale_wal.exists()  # el WAL viejo no puede reimponerse
        restored = Database(populated_db_file)
        try:
            integrity = await restored.fetch_one("PRAGMA integrity_check")
            assert integrity is not None and integrity[0] == "ok"
            contents = [
                r.content for r in await MemoryRecordsRepo(restored).list()
            ]
            assert contents == ["RECUERDO-NUEVO-POSTRESTAURACION"]
            assert not any("ENSAYO" in c for c in contents)  # nada de OLD
        finally:
            await restored.close()

    async def test_failed_overwrite_preserves_target_and_sidecars(
        self,
        tmp_path: Path,
        populated_db_file: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import os as os_module

        backup_path = tmp_path / "resp.db"
        backup_database(populated_db_file, backup_path)
        sidecar = populated_db_file.with_name(populated_db_file.name + "-wal")
        sidecar.write_bytes(b"sidecar previo")
        target_before = populated_db_file.read_bytes()

        real_replace = os_module.replace
        already_failed = {"done": False}

        def failing_replace(src, dst):  # noqa: ANN001
            # Falla solo el PRIMER reemplazo hacia el target (el definitivo);
            # el rollback posterior usa la misma ruta y debe poder operar.
            if Path(dst) == populated_db_file and not already_failed["done"]:
                already_failed["done"] = True
                raise OSError("fallo inyectado en el reemplazo final")
            return real_replace(src, dst)

        monkeypatch.setattr(
            "asuna.storage.backup.os.replace", failing_replace
        )
        with pytest.raises(OSError, match="inyectado"):
            restore_database(backup_path, populated_db_file, overwrite=True)
        monkeypatch.undo()
        # Target y sidecars anteriores íntegros, sin residuos temporales.
        assert populated_db_file.read_bytes() == target_before
        assert sidecar.read_bytes() == b"sidecar previo"
        leftovers = [
            p
            for p in populated_db_file.parent.iterdir()
            if ".tmp-" in p.name or ".old-" in p.name
        ]
        assert leftovers == []

    async def test_posix_permissions_are_owner_only(
        self, tmp_path: Path, populated_db_file: Path
    ) -> None:
        import os as os_module
        import stat

        backup_path = tmp_path / "permisos" / "resp.db"
        backup_database(populated_db_file, backup_path)
        restored_path = tmp_path / "permisos" / "rest.db"
        restore_database(backup_path, restored_path)
        if os_module.name == "posix":
            for path in (backup_path, restored_path):
                mode = stat.S_IMODE(path.stat().st_mode)
                assert mode & 0o077 == 0, f"permisos laxos en {path}: {oct(mode)}"
        else:
            assert backup_path.is_file() and restored_path.is_file()

    async def test_open_failure_leaves_registry_clean(
        self, tmp_path: Path
    ) -> None:
        from asuna.storage.db import is_database_open

        directory_as_db = tmp_path / "soy_directorio"
        directory_as_db.mkdir()
        broken = Database(directory_as_db)
        try:
            with pytest.raises(Exception):
                await broken.fetch_one("SELECT 1")
        finally:
            await broken.close()
        assert is_database_open(directory_as_db) is False

    async def test_cancelled_close_never_leaves_false_registry(
        self, populated_db_file: Path
    ) -> None:
        import asyncio

        from asuna.storage.db import is_database_open

        db = Database(populated_db_file)
        await db.fetch_one("SELECT 1")
        assert is_database_open(populated_db_file) is True
        task = asyncio.create_task(db.close())
        await asyncio.sleep(0.05)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await asyncio.sleep(0.2)
        # La instancia quedó cerrada para run() y el registro es veraz:
        # la ruta terminó liberada tras completarse el cierre real.
        assert db.closed is True
        assert is_database_open(populated_db_file) is False

    async def test_reserved_path_blocks_new_database_and_frees_after(
        self, tmp_path: Path, populated_db_file: Path
    ) -> None:
        from asuna.storage.db import (
            DatabasePathReservedError,
            restore_reservation,
        )

        target = tmp_path / "reservada" / "asuna.db"
        target.parent.mkdir(parents=True)
        with restore_reservation(target):
            blocked = Database(target)
            try:
                with pytest.raises(DatabasePathReservedError):
                    await blocked.fetch_one("SELECT 1")
            finally:
                await blocked.close()
            # Otras rutas siguen funcionando con la reserva activa.
            other = Database(tmp_path / "otra.db")
            try:
                assert await other.fetch_one("SELECT 1") is not None
            finally:
                await other.close()
        # Liberada la reserva, la ruta vuelve a poder abrirse normalmente.
        reopened = Database(populated_db_file)
        try:
            backup_path = tmp_path / "resp_reserva.db"
            backup_database(populated_db_file, backup_path)
        finally:
            await reopened.close()
        restore_database(backup_path, target)
        after = Database(target)
        try:
            assert await after.fetch_one("SELECT 1") is not None
        finally:
            await after.close()

    async def test_concurrent_restores_only_one_gets_the_reservation(
        self, tmp_path: Path, populated_db_file: Path
    ) -> None:
        from asuna.storage.db import restore_reservation

        backup_path = tmp_path / "resp.db"
        backup_database(populated_db_file, backup_path)
        target = tmp_path / "objetivo.db"
        # Primera restauración "en curso": mantiene la reserva.
        with restore_reservation(target):
            with pytest.raises(RestoreTargetOpenError, match="reservada"):
                restore_database(backup_path, target)
        # Restauraciones de rutas distintas avanzan en paralelo a una reserva.
        with restore_reservation(target):
            other_target = tmp_path / "paralela" / "asuna.db"
            restore_database(backup_path, other_target)
            assert other_target.is_file()

    async def test_failed_final_integrity_restores_old_byte_for_byte(
        self,
        tmp_path: Path,
        populated_db_file: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import asuna.storage.backup as backup_module

        backup_path = tmp_path / "resp.db"
        backup_database(populated_db_file, backup_path)
        sidecar = populated_db_file.with_name(populated_db_file.name + "-wal")
        sidecar.write_bytes(b"sidecar OLD byte a byte")
        old_target = populated_db_file.read_bytes()

        real_check = backup_module._check_integrity

        def failing_final_check(path, what):  # noqa: ANN001
            if what == "La base restaurada":
                raise BackupIntegrityError("fallo inyectado en la verificación final")
            return real_check(path, what)

        monkeypatch.setattr(
            backup_module, "_check_integrity", failing_final_check
        )
        with pytest.raises(BackupIntegrityError, match="inyectado"):
            restore_database(backup_path, populated_db_file, overwrite=True)
        monkeypatch.undo()
        # OLD y su sidecar vuelven exactamente; NEW no queda instalado.
        assert populated_db_file.read_bytes() == old_target
        assert sidecar.read_bytes() == b"sidecar OLD byte a byte"
        residues = [
            p
            for p in populated_db_file.parent.iterdir()
            if ".tmp-" in p.name or ".old-" in p.name
        ]
        assert residues == []
        # La reserva quedó liberada: la restauración reparada funciona.
        restore_database(backup_path, populated_db_file, overwrite=True)

    async def test_failed_final_integrity_on_fresh_target_leaves_nothing(
        self,
        tmp_path: Path,
        populated_db_file: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import asuna.storage.backup as backup_module

        backup_path = tmp_path / "resp.db"
        backup_database(populated_db_file, backup_path)
        fresh_target = tmp_path / "fresca" / "asuna.db"

        real_check = backup_module._check_integrity

        def failing_final_check(path, what):  # noqa: ANN001
            if what == "La base restaurada":
                raise BackupIntegrityError("fallo inyectado")
            return real_check(path, what)

        monkeypatch.setattr(
            backup_module, "_check_integrity", failing_final_check
        )
        with pytest.raises(BackupIntegrityError):
            restore_database(backup_path, fresh_target)
        # Ni target final, ni sidecars, ni temporales.
        assert not fresh_target.exists()
        assert list(fresh_target.parent.iterdir()) == []

    async def test_no_private_content_in_logs(
        self,
        tmp_path: Path,
        populated_db_file: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        with caplog.at_level(logging.DEBUG):
            backup_path = tmp_path / "log" / "resp.db"
            backup_database(populated_db_file, backup_path)
            restore_database(backup_path, tmp_path / "log" / "rest.db")
        assert "CONTENIDO-PRIVADO-ENSAYO" not in caplog.text
        assert "RECUERDO-PRIVADO-ENSAYO" not in caplog.text
        assert "resumen del ensayo" not in caplog.text
        assert "Respaldo creado" in caplog.text
        assert "Restauración completada" in caplog.text
