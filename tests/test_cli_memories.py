"""Pruebas de la CLI de memoria: clave requerida, list/show/forget con
sensibilidad y confirmación, exclusiones. Sin LLM."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from asuna.config.settings import AsunaSettings
from asuna.core.memory.models import MemoryCandidate, MemoryClass, ProvenanceKind
from asuna.core.memory.service import MemoryService
from asuna.interfaces.cli.main import run_memories
from asuna.security.crypto import FieldCrypto
from asuna.security.keyed_digest import KeyedDigest
from asuna.security.secrets import generate_master_key
from asuna.storage.db import Database
from asuna.storage.migrations_runner import apply_migrations
from asuna.storage.repos.memories import MemoriesRepo
from asuna.storage.repos.memory_exclusions import MemoryExclusionsRepo
from asuna.storage.repos.proposal_reservations import ProposalReservationsRepo

KEY = generate_master_key()
NOW = datetime(2026, 7, 22, 16, 0, 0, tzinfo=timezone.utc)


def make_settings(tmp_path: Path, with_key: bool = True) -> AsunaSettings:
    values: dict[str, object] = {
        "_env_file": None,
        "paths": {"data_dir": tmp_path / "data", "persona_dir": tmp_path},
    }
    if with_key:
        values["master_key"] = KEY
    return AsunaSettings(**values)  # type: ignore[arg-type]


async def seed(settings: AsunaSettings, content: str, class_) -> str:
    db = Database(settings.paths.db_file)
    try:
        await apply_migrations(db)
        svc = MemoryService(
            MemoriesRepo(db), MemoryExclusionsRepo(db),
            ProposalReservationsRepo(db), FieldCrypto(KEY.encode("ascii")),
            KeyedDigest(KEY.encode("ascii")), owner_id="max",
            clock=lambda: NOW,
        )
        await svc.propose("cli", MemoryCandidate(
            content=content, memory_class=class_,
            provenance_kind=ProvenanceKind.EXPLICIT_REQUEST,
        ))
        result = await svc.confirm("cli")
        if result.kind == "reinforced_needed":
            result = await svc.confirm("cli")
        return result.view.id
    finally:
        await db.close()


def args(**kwargs: object) -> SimpleNamespace:
    return SimpleNamespace(**kwargs)


class TestKeyRequirement:
    async def test_fails_without_key(self, tmp_path: Path, capsys) -> None:
        settings = make_settings(tmp_path, with_key=False)
        code = await run_memories(settings, args(memories_command="list"))
        assert code == 2
        assert "clave maestra" in capsys.readouterr().err
        assert not settings.paths.db_file.exists()


class TestCommands:
    async def test_list_and_show(self, tmp_path: Path, capsys) -> None:
        settings = make_settings(tmp_path)
        mid = await seed(settings, "café sin azúcar", MemoryClass.PREFERENCE)
        assert await run_memories(settings, args(memories_command="list")) == 0
        out = capsys.readouterr().out
        assert "café sin azúcar" in out and mid[:8] in out
        assert await run_memories(
            settings, args(memories_command="show", id=mid[:8], si=False)
        ) == 0
        assert "café sin azúcar" in capsys.readouterr().out

    async def test_sensitive_hidden_in_list_and_show(
        self, tmp_path: Path, capsys
    ) -> None:
        settings = make_settings(tmp_path)
        mid = await seed(
            settings, "mi meta de ahorro es grande", MemoryClass.PROJECT
        )
        await run_memories(settings, args(memories_command="list"))
        out = capsys.readouterr().out
        assert "(privado)" in out and "ahorro" not in out
        # show sin --si rechaza el sensible.
        code = await run_memories(
            settings, args(memories_command="show", id=mid[:8], si=False)
        )
        assert code == 1
        assert "sensible" in capsys.readouterr().err
        # show con --si lo revela.
        assert await run_memories(
            settings, args(memories_command="show", id=mid[:8], si=True)
        ) == 0
        assert "ahorro" in capsys.readouterr().out

    async def test_forget_requires_si(self, tmp_path: Path, capsys) -> None:
        settings = make_settings(tmp_path)
        mid = await seed(settings, "algo para olvidar", MemoryClass.PREFERENCE)
        code = await run_memories(
            settings, args(memories_command="forget", id=mid[:8], si=False)
        )
        assert code == 1
        assert "Confirmación requerida" in capsys.readouterr().out
        assert await run_memories(
            settings, args(memories_command="forget", id=mid[:8], si=True)
        ) == 0
        assert "lo olvidé" in capsys.readouterr().out

    async def test_correct_asks_content_interactively(
        self, tmp_path: Path, capsys
    ) -> None:
        settings = make_settings(tmp_path)
        mid = await seed(settings, "Leo cumple el 15", MemoryClass.PERSON)
        # El contenido nuevo se pide con `reader`; NO por argumento.
        code = await run_memories(
            settings,
            args(
                memories_command="correct", id=mid[:8],
                reader=lambda p: "Leo cumple el 16",
                asker=lambda p: "si",
            ),
        )
        assert code == 0
        assert "Listo, lo corregí." in capsys.readouterr().out
        # El comando no acepta contenido por argumento (no existe tal campo).
        assert not hasattr(
            args(memories_command="correct", id=mid[:8]), "content"
        )

    async def test_correct_cancel(self, tmp_path: Path, capsys) -> None:
        settings = make_settings(tmp_path)
        mid = await seed(settings, "Leo cumple el 15", MemoryClass.PERSON)
        code = await run_memories(
            settings,
            args(
                memories_command="correct", id=mid[:8],
                reader=lambda p: "Leo cumple el 16",
                asker=lambda p: "no",
            ),
        )
        assert code == 1
        assert "Cancelado" in capsys.readouterr().out

    async def test_exclusions_list_and_clear(self, tmp_path: Path, capsys) -> None:
        settings = make_settings(tmp_path)
        # Propone y rechaza para dejar una exclusión.
        db = Database(settings.paths.db_file)
        try:
            await apply_migrations(db)
            svc = MemoryService(
                MemoriesRepo(db), MemoryExclusionsRepo(db),
                ProposalReservationsRepo(db), FieldCrypto(KEY.encode("ascii")),
                KeyedDigest(KEY.encode("ascii")), owner_id="max", clock=lambda: NOW,
            )
            await svc.propose("s1", MemoryCandidate(
                content="no me guardes esto", memory_class=MemoryClass.PREFERENCE,
                provenance_kind=ProvenanceKind.EXPLICIT_REQUEST,
            ))
            await svc.reject("s1")
        finally:
            await db.close()
        assert await run_memories(
            settings, args(memories_command="exclusions", clear=False)
        ) == 0
        out = capsys.readouterr().out
        assert "cotidiano" in out
        # No filtra contenido.
        assert "no me guardes esto" not in out
        assert await run_memories(
            settings, args(memories_command="exclusions", clear=True)
        ) == 0
        assert "eliminadas" in capsys.readouterr().out.lower()
