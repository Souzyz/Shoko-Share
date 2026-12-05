"""M2-B1 · CLI real de enlaces: `python -m asuna memories links ...` con
identificadores explícitos. Sin LLM, sin lenguaje natural."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from asuna.config.settings import AsunaSettings
from asuna.core.memory.models import MemoryCandidate, MemoryClass, ProvenanceKind
from asuna.core.memory.service import MemoryService
from asuna.interfaces.cli.main import build_parser, run_memories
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
SECRETO = "SECRETO-CLI-ENLACE"


def make_settings(tmp_path: Path) -> AsunaSettings:
    # El rate-limit real (2 propuestas mostradas por hora) se comparte con las
    # correcciones de recuerdos; estas pruebas encadenan varias en un minuto.
    return AsunaSettings(**{  # type: ignore[arg-type]
        "_env_file": None, "master_key": KEY,
        "paths": {"data_dir": tmp_path / "data", "persona_dir": tmp_path},
        "memory_functional": {"max_proposals_per_hour": 100},
    })


async def seed(settings: AsunaSettings, content: str, clase: MemoryClass = MemoryClass.PREFERENCE) -> str:
    db = Database(settings.paths.db_file)
    try:
        await apply_migrations(db)
        svc = MemoryService(
            MemoriesRepo(db), MemoryExclusionsRepo(db), ProposalReservationsRepo(db),
            FieldCrypto(KEY.encode("ascii")), KeyedDigest(KEY.encode("ascii")), owner_id="max",
            clock=lambda: NOW, max_proposals_per_hour=100)
        session = f"seed-{content[:10]}"
        await svc.propose(session, MemoryCandidate(
            content=content, memory_class=clase, provenance_kind=ProvenanceKind.EXPLICIT_REQUEST))
        r = await svc.confirm(session)
        if r.kind == "reinforced_needed":
            r = await svc.confirm(session)
        return r.view.id
    finally:
        await db.close()


def args(**kwargs: object) -> SimpleNamespace:
    base = {"memories_command": "links", "si": False, "limit": 20}
    base.update(kwargs)
    return SimpleNamespace(**base)


class TestParser:
    def test_los_comandos_existen_en_el_parser_real(self) -> None:
        parser = build_parser()
        ns = parser.parse_args(["memories", "links", "propose", "aaa", "bbb"])
        assert (ns.command, ns.memories_command, ns.links_command, ns.a, ns.b) == (
            "memories", "links", "propose", "aaa", "bbb")
        assert parser.parse_args(["memories", "links", "confirm"]).links_command == "confirm"
        assert parser.parse_args(["memories", "links", "reject"]).links_command == "reject"
        ns = parser.parse_args(["memories", "links", "list", "--limit", "5"])
        assert (ns.links_command, ns.limit) == ("list", 5)
        ns = parser.parse_args(["memories", "links", "unlink", "abc", "--si"])
        assert (ns.links_command, ns.id, ns.si) == ("unlink", "abc", True)
        assert parser.parse_args(["memories", "links", "reconfirm", "abc"]).links_command == "reconfirm"


class TestFlujoCompleto:
    async def test_proponer_confirmar_listar_desvincular(self, tmp_path: Path, capsys) -> None:
        s = make_settings(tmp_path)
        a = await seed(s, "me gusta el jazz")
        b = await seed(s, "odio madrugar")
        assert await run_memories(s, args(links_command="propose", a=a[:8], b=b[:8])) == 0
        out = capsys.readouterr().out
        assert "me gusta el jazz" in out and "odio madrugar" in out and "links confirm" in out
        assert await run_memories(s, args(links_command="confirm")) == 0
        out = capsys.readouterr().out
        assert "relacion" in out.lower()
        link_id = [t for t in out.split() if len(t) == 32][0]
        assert await run_memories(s, args(links_command="list")) == 0
        out = capsys.readouterr().out
        assert link_id[:8] in out and "me gusta el jazz" in out and "odio madrugar" in out and "vigente" in out
        assert await run_memories(s, args(links_command="unlink", id=link_id[:8], si=False)) == 1
        assert "Confirmación requerida" in capsys.readouterr().out
        assert await run_memories(s, args(links_command="unlink", id=link_id[:8], si=True)) == 0
        assert "desvincul" in capsys.readouterr().out.lower()
        assert await run_memories(s, args(links_command="list")) == 0
        assert "Sin enlaces" in capsys.readouterr().out

    async def test_rechazar_y_sin_propuesta(self, tmp_path: Path, capsys) -> None:
        s = make_settings(tmp_path)
        a, b = await seed(s, "uno"), await seed(s, "dos")
        assert await run_memories(s, args(links_command="confirm")) == 1
        assert "No hay ninguna propuesta" in capsys.readouterr().out
        assert await run_memories(s, args(links_command="propose", a=a, b=b)) == 0
        capsys.readouterr()
        assert await run_memories(s, args(links_command="reject")) == 0
        assert "Cancelad" in capsys.readouterr().out
        assert await run_memories(s, args(links_command="confirm")) == 1

    async def test_extremo_privado_e_inexistente_mismo_mensaje(self, tmp_path: Path, capsys) -> None:
        s = make_settings(tmp_path)
        a = await seed(s, "cotidiano")
        privado = await seed(s, f"vivo en la calle {SECRETO} 100", MemoryClass.PRACTICAL_FACT)
        assert await run_memories(s, args(links_command="propose", a=a, b=privado)) == 1
        err1 = capsys.readouterr().err
        assert await run_memories(s, args(links_command="propose", a=a, b="ffffffff")) == 1
        err2 = capsys.readouterr().err
        assert err1 == err2 and SECRETO not in err1

    async def test_desactualizado_y_reconfirmar(self, tmp_path: Path, capsys) -> None:
        s = make_settings(tmp_path)
        a, b = await seed(s, "Leo cumple el 15"), await seed(s, "regalo para Leo")
        assert await run_memories(s, args(links_command="propose", a=a, b=b)) == 0
        assert await run_memories(s, args(links_command="confirm")) == 0
        capsys.readouterr()
        # Corrección real por la CLI existente (contenido interactivo).
        assert await run_memories(s, SimpleNamespace(
            memories_command="correct", id=a[:8], reader=lambda _p: "Leo cumple el 16",
            asker=lambda _p: "si")) == 0
        capsys.readouterr()
        assert await run_memories(s, args(links_command="list")) == 0
        out = capsys.readouterr().out
        assert "desactualizado" in out and "Leo cumple el 16" in out and "Leo cumple el 15" not in out
        link_id = [t for t in out.split() if len(t) == 8 and t.startswith("[")] or None
        assert await run_memories(s, args(links_command="reconfirm", id=out.split("[")[1].split("]")[0])) == 0
        out = capsys.readouterr().out
        assert "Leo cumple el 16" in out and "links confirm" in out
        assert await run_memories(s, args(links_command="confirm")) == 0
        capsys.readouterr()
        assert await run_memories(s, args(links_command="list")) == 0
        out = capsys.readouterr().out
        assert "vigente" in out and "desactualizado" not in out
