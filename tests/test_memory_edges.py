"""Bordes remediados: fuga de sugerencia del LLM en session_state, idempotencia
conversacional, ABA al convertir selección, autocura de payloads expirados y
restauración productiva con invalidación de contexto."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from asuna.core.memory.capability import (
    SUGGEST_MEMORY_TOOL_NAME,
    MemoryCapability,
)
from asuna.core.memory.models import (
    MemoryCandidate,
    MemoryClass,
    MemoryConflictError,
    PendingProposalExistsError,
    ProvenanceKind,
    Sensitivity,
)
from asuna.core.memory.restore import restore_asuna
from asuna.core.memory.retrieval import MemoryRetrievalService
from asuna.core.memory.service import MemoryService
from asuna.core.conversation import ConversationService
from asuna.core.scope_guard import ScopeGuard
from asuna.core.session import SessionService
from asuna.llm.gateway import LLMGateway
from asuna.llm.models import LLMResponse, ToolCallRequest, UsageMetadata
from asuna.llm.providers.fake import FakeProvider
from asuna.memory.store import WorkingMemoryService
from asuna.persona.loader import PersonaLoader
from asuna.security.crypto import FieldCrypto
from asuna.security.keyed_digest import KeyedDigest
from asuna.security.secrets import generate_master_key
from asuna.storage.backup import backup_database
from asuna.storage.db import Database
from asuna.storage.migrations_runner import apply_migrations
from asuna.storage.repos.context_cutoff import ContextCutoffRepo
from asuna.storage.repos.memories import MemoriesRepo
from asuna.storage.repos.memory_exclusions import MemoryExclusionsRepo
from asuna.storage.repos.memory_records import MemoryRecordsRepo
from asuna.storage.repos.memory_selections import MemorySelectionsRepo
from asuna.storage.repos.proposal_reservations import ProposalReservationsRepo
from asuna.storage.repos.session_state import SessionStateRepo

NOW = datetime(2026, 7, 22, 16, 0, 0, tzinfo=timezone.utc)
KEY = generate_master_key().encode("ascii")
SUGG_TRAP = "JAZZTRAMPAXYZ"

PERSONA_FILES = {
    "principios.md": "# Principios\nSoy ASUNA.",
    "comunicacion.md": "# Comunicación\nClara.",
    "preferencias.yaml": "idioma:\n  principal: es-MX\n",
    "limites.md": "# Límites\nNo invento.",
}


class Clock:
    def __init__(self, m: datetime) -> None:
        self.m = m

    def __call__(self) -> datetime:
        return self.m

    def advance(self, **k: int) -> None:
        self.m = self.m + timedelta(**k)


async def make_db(tmp_path: Path) -> Database:
    db = Database(tmp_path / "asuna.db")
    await apply_migrations(db)
    return db


def mem_service(db: Database, clock: Clock) -> MemoryService:
    return MemoryService(
        MemoriesRepo(db), MemoryExclusionsRepo(db),
        ProposalReservationsRepo(db), FieldCrypto(KEY), KeyedDigest(KEY),
        owner_id="max", selections=MemorySelectionsRepo(db), clock=clock,
    )


def _cand(content: str, cls=MemoryClass.PREFERENCE) -> MemoryCandidate:
    return MemoryCandidate(
        content=content, memory_class=cls,
        provenance_kind=ProvenanceKind.EXPLICIT_REQUEST,
    )


async def _save(svc: MemoryService, session: str, content: str) -> str:
    await svc.propose(session, _cand(content))
    r = await svc.confirm(session)
    if r.kind == "reinforced_needed":
        r = await svc.confirm(session)
    return r.view.id


def suggestion_response(text, content, clase=None) -> LLMResponse:
    params = {"content": content}
    if clase:
        params["clase"] = clase
    return LLMResponse(
        text=text, provider="fake",
        tool_calls=(ToolCallRequest(tool_name=SUGGEST_MEMORY_TOOL_NAME, params=params),),
        usage=UsageMetadata(input_tokens=10, output_tokens=5),
    )


async def make_conv(tmp_path: Path, provider: FakeProvider, clock: Clock):
    persona = tmp_path / "persona"
    persona.mkdir()
    for n, c in PERSONA_FILES.items():
        (persona / n).write_text(c, encoding="utf-8")
    db = await make_db(tmp_path)
    crypto, digest = FieldCrypto(KEY), KeyedDigest(KEY)
    svc = MemoryService(
        MemoriesRepo(db), MemoryExclusionsRepo(db),
        ProposalReservationsRepo(db), crypto, digest, owner_id="max",
        selections=MemorySelectionsRepo(db), clock=clock,
    )
    conv = ConversationService(
        persona_loader=PersonaLoader(persona),
        session=SessionService(SessionStateRepo(db)),
        working_memory=WorkingMemoryService(MemoryRecordsRepo(db), ttl_hours=36),
        gateway=LLMGateway(provider),
        scope_guard=ScopeGuard(),
        memories=MemoryCapability(svc, "max"),
        memory_retrieval=MemoryRetrievalService(MemoriesRepo(db), crypto, digest),
        cutoff_repo=ContextCutoffRepo(db),
        owner_id="max",
    )
    return db, conv, svc


async def _find_plaintext(db: Database, needle: str) -> list[tuple[str, str]]:
    hits: list[tuple[str, str]] = []
    tables = await db.fetch_all(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
    )
    for t in (r["name"] for r in tables):
        for row in await db.fetch_all(f"SELECT * FROM {t}"):  # noqa: S608
            for k in row.keys():
                v = row[k]
                if v is None:
                    continue
                text = v.decode("utf-8", "ignore") if isinstance(v, bytes) else str(v)
                if needle in text:
                    hits.append((t, k))
    return hits


class TestSuggestionPlaintextRedacted:
    @pytest.mark.parametrize("with_text", [True, False])
    async def test_suggestion_not_persisted_in_plaintext(
        self, tmp_path: Path, with_text: bool
    ) -> None:
        text = "¡Claro!" if with_text else None
        provider = FakeProvider(script=[
            suggestion_response(text, f"al usuario le gusta el {SUGG_TRAP}", "preference")
        ])
        clock = Clock(NOW)
        db, conv, svc = await make_conv(tmp_path, provider, clock)
        try:
            reply = await conv.handle("s1", "hola, cuéntame algo", now=clock())
            # La interfaz SÍ ve la propuesta exacta.
            assert SUGG_TRAP in reply.text and "recuerde esto" in reply.text
            assert provider.call_count == 1
            # Pero session_state NO tiene el contenido; solo un marcador.
            snap = await SessionService(SessionStateRepo(db)).load("s1")
            joined = "\n".join(t.content for t in snap.turns)
            assert SUGG_TRAP not in joined
            assert "propuesta sugerida mostrada" in joined
            if with_text:
                assert "¡Claro!" in joined  # el texto normal sí se conserva
            # Escaneo GLOBAL: el trampa solo vive cifrado.
            assert await _find_plaintext(db, SUGG_TRAP) == []
        finally:
            await db.close()

    async def test_acceptance_and_rejection_keep_plaintext_out(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        provider = FakeProvider(script=[
            suggestion_response("Va.", f"al usuario le gusta el {SUGG_TRAP}", "preference"),
            suggestion_response("Otra.", f"al usuario le encanta {SUGG_TRAP}dos", "preference"),
        ])
        clock = Clock(NOW)
        db, conv, svc = await make_conv(tmp_path, provider, clock)
        try:
            with caplog.at_level(logging.DEBUG):
                # Aceptación.
                await conv.handle("s1", "hola", now=clock())
                acc = await conv.handle("s1", "sí", now=clock())
                assert acc.text == "Listo, ya lo recuerdo."
                assert len(await MemoriesRepo(db).list_active("max")) == 1
                # Rechazo (segunda sugerencia en otra sesión).
                await conv.handle("s2", "hey", now=clock())
                rej = await conv.handle("s2", "no", now=clock())
                assert "no lo guardo" in rej.text
            # Ni contenido aceptado ni rechazado en claro en ninguna columna.
            assert await _find_plaintext(db, SUGG_TRAP) == []
            assert SUGG_TRAP not in caplog.text
        finally:
            await db.close()


class TestConversationalIdempotency:
    async def test_repeated_confirm_replays_evidence_zero_llm(
        self, tmp_path: Path
    ) -> None:
        provider = FakeProvider(script=["chiste va"])
        clock = Clock(NOW)
        db, conv, svc = await make_conv(tmp_path, provider, clock)
        try:
            await conv.handle("s1", "recuerda que me gusta el jazz", now=clock())
            first = await conv.handle("s1", "sí", now=clock())
            assert first.text == "Listo, ya lo recuerdo."
            assert first.memory_evidence  # evidencia presente
            assert provider.call_count == 0  # nada de LLM en el flujo de memoria
            # Repetir "sí": misma evidencia, cero LLM, cero segunda mutación.
            # CAMBIO DE EXPECTATIVA DECLARADO (M2-D3, opción (a) autorizada por
            # el usuario): la evidencia repetida es IDÉNTICA, pero viaja por
            # `historical_memory_evidence`, no por el canal de ejecución. Así
            # no produce un impulso de presencia ni tono de guardado por una
            # operación que ya había ocurrido. Hasta `2cb7122` iba por
            # `memory_evidence` y la presencia subía una vez por repetición.
            repeat = await conv.handle("s1", "sí", now=clock())
            assert repeat.text == "Listo, ya lo recuerdo."
            assert repeat.memory_evidence == ()
            assert repeat.historical_memory_evidence == first.memory_evidence
            assert repeat.llm_called is False
            assert provider.call_count == 0
            assert len(await MemoriesRepo(db).list_active("max")) == 1
        finally:
            await db.close()

    async def test_normal_message_not_captured_by_active_ledger(
        self, tmp_path: Path
    ) -> None:
        provider = FakeProvider(script=["un chiste bueno"])
        clock = Clock(NOW)
        db, conv, svc = await make_conv(tmp_path, provider, clock)
        try:
            await conv.handle("s1", "recuerda que me gusta el jazz", now=clock())
            await conv.handle("s1", "sí", now=clock())
            assert provider.call_count == 0
            # Un mensaje NORMAL (no lexema de confirmación) durante la vigencia
            # del ledger va al proveedor, no lo intercepta el replay.
            reply = await conv.handle("s1", "cuéntame un chiste", now=clock())
            assert reply.llm_called is True
            assert reply.provider == "fake"
            assert provider.call_count == 1
        finally:
            await db.close()

    async def test_confirm_outside_ttl_is_normal(self, tmp_path: Path) -> None:
        provider = FakeProvider(script=["claro que sí"])
        clock = Clock(NOW)
        db, conv, svc = await make_conv(tmp_path, provider, clock)
        try:
            await conv.handle("s1", "recuerda que me gusta el te", now=clock())
            await conv.handle("s1", "sí", now=clock())
            # Fuera del TTL (10 min), un "sí" ya no reproduce: flujo normal.
            clock.advance(minutes=30)
            reply = await conv.handle("s1", "sí", now=clock())
            assert reply.llm_called is True
            assert provider.call_count == 1
        finally:
            await db.close()


class TestSelectionToCorrectionABA:
    async def test_expired_selection_conversion_never_touches_reminder(
        self, tmp_path: Path
    ) -> None:
        db = await make_db(tmp_path)
        try:
            clock = Clock(NOW)
            svc = mem_service(db, clock)
            res = ProposalReservationsRepo(db)
            mid = await _save(svc, "setup", "Ana llega a las 5")
            target = await MemoriesRepo(db).get("max", mid)
            ref = (await svc.resolve("Ana", allowed=(
                Sensitivity.EVERYDAY, Sensitivity.PERSONAL,
                Sensitivity.PRIVATE, Sensitivity.HIGHLY_SENSITIVE,
            )))[0]
            # Selección A (memoria) en la sesión S.
            await svc.create_selection(
                "S", "correct", [ref], stage="awaiting_content",
                chosen_id=ref.id, chosen_version=ref.row_version,
            )
            sel = await db.fetch_one(
                "SELECT id FROM memory_selections WHERE owner_id='max'"
                " AND session_id='S'"
            )
            sel_id = sel["id"]
            assert await res.active_domain("max", "S", clock()) == "memory"
            # A expira; reminder B toma la sesión S.
            clock.advance(minutes=15)
            await res.reserve(
                "max", "S", "reminder", "REMINDER-B", clock(),
                clock() + timedelta(minutes=10), lambda c: None,
            )
            assert await res.active_domain("max", "S", clock()) == "reminder"
            # Conversión TARDÍA de A: falla como conflicto seguro y NO toca B.
            with pytest.raises(MemoryConflictError):
                await svc.build_correction_from_selection(
                    "S", sel_id, 0, mid, target.row_version, "Ana llega a las 6"
                )
            row = await db.fetch_one(
                "SELECT domain, proposal_ref FROM proposal_reservations"
                " WHERE owner_id='max' AND session_id='S'"
            )
            assert row["domain"] == "reminder"
            assert row["proposal_ref"] == "REMINDER-B"
            # No se insertó ninguna propuesta de corrección.
            assert await db.fetch_all(
                "SELECT id FROM memories WHERE status='proposed'"
            ) == []
        finally:
            await db.close()


class TestExpiredPayloadSelfHeal:
    async def test_expired_proposal_then_new_proposal_works(
        self, tmp_path: Path
    ) -> None:
        db = await make_db(tmp_path)
        try:
            clock = Clock(NOW)
            svc = mem_service(db, clock)
            await svc.propose("S", _cand("primera propuesta"))
            clock.advance(minutes=15)  # expira
            # La sesión se reutiliza de inmediato: sin IntegrityError.
            await svc.propose("S", _cand("segunda propuesta"))
            r = await svc.confirm("S")
            assert r.kind == "activated"
            assert len(await MemoriesRepo(db).list_active("max")) == 1
            assert await db.fetch_all(
                "SELECT id FROM memories WHERE status='proposed'"
            ) == []
        finally:
            await db.close()

    async def test_expired_selection_then_new_selection_works(
        self, tmp_path: Path
    ) -> None:
        db = await make_db(tmp_path)
        try:
            clock = Clock(NOW)
            svc = mem_service(db, clock)
            mid = await _save(svc, "setup", "Beto viene el jueves")
            ref = (await svc.resolve("Beto", allowed=(
                Sensitivity.EVERYDAY, Sensitivity.PERSONAL,
            )))[0]
            await svc.create_selection(
                "S", "correct", [ref], stage="awaiting_content",
                chosen_id=ref.id, chosen_version=ref.row_version,
            )
            clock.advance(minutes=15)  # expira
            ok = await svc.create_selection(
                "S", "show", [ref], stage="awaiting_confirm",
                chosen_id=ref.id, chosen_version=ref.row_version,
            )
            assert ok
            assert await svc.get_selection("S") is not None
            rows = await db.fetch_all(
                "SELECT id FROM memory_selections WHERE owner_id='max'"
                " AND session_id='S'"
            )
            assert len(rows) == 1
        finally:
            await db.close()

    async def test_concurrent_proposals_at_expiry_one_wins(
        self, tmp_path: Path
    ) -> None:
        db = await make_db(tmp_path)
        try:
            clock = Clock(NOW)
            svc = mem_service(db, clock)
            await svc.propose("S", _cand("vieja"))
            clock.advance(minutes=15)  # expira justo antes de la carrera
            results = await asyncio.gather(
                svc.propose("S", _cand("nueva A")),
                svc.propose("S", _cand("nueva B")),
                return_exceptions=True,
            )
            oks = [r for r in results if not isinstance(r, Exception)]
            errs = [r for r in results if isinstance(r, Exception)]
            assert len(oks) == 1
            assert all(isinstance(e, PendingProposalExistsError) for e in errs)
            proposed = await db.fetch_all(
                "SELECT id FROM memories WHERE status='proposed'"
            )
            assert len(proposed) == 1
        finally:
            await db.close()


class TestRestoreEntryPoint:
    async def _make_backup(self, tmp_path: Path) -> Path:
        src = tmp_path / "src" / "asuna.db"
        db = Database(src)
        await apply_migrations(db)
        svc = mem_service(db, Clock(NOW))
        await _save(svc, "s", "cafe sin azucar respaldo")
        await db.close()
        backup = tmp_path / "resp.db"
        backup_database(src, backup)
        return backup

    async def test_restore_asuna_advances_cutoff_after_backup(
        self, tmp_path: Path
    ) -> None:
        backup = await self._make_backup(tmp_path)
        target = tmp_path / "rest" / "asuna.db"
        restore_moment = NOW + timedelta(days=2)
        outcome = await restore_asuna(
            backup, target, "max", now=restore_moment
        )
        assert outcome.restored is True
        assert outcome.context_invalidated is True
        assert outcome.cutoff_at == restore_moment
        assert outcome.warning is None
        # El corte quedó POSTERIOR al respaldo (que era en NOW).
        db = Database(target)
        try:
            cutoff = await ContextCutoffRepo(db).get("max")
            assert cutoff == restore_moment
            assert cutoff > NOW
        finally:
            await db.close()

    async def test_restore_asuna_failclosed_when_invalidation_fails(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        backup = await self._make_backup(tmp_path)
        target = tmp_path / "rest2" / "asuna.db"

        async def boom(*_a, **_k):  # noqa: ANN002, ANN003
            raise RuntimeError("fallo inyectado en invalidacion")

        import asuna.core.memory.restore as restore_mod
        monkeypatch.setattr(
            restore_mod, "invalidate_context_after_restore", boom
        )
        outcome = await restore_asuna(backup, target, "max", now=NOW)
        # Fail-closed honesto: instalado pero NO invalidado, con advertencia.
        assert outcome.restored is True
        assert outcome.context_invalidated is False
        assert outcome.warning is not None
        assert target.is_file()  # el respaldo sí quedó instalado

    async def test_cancel_during_invalidation_completes_then_propagates(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from asuna.storage.db import is_database_open
        import asuna.core.memory.restore as restore_mod

        backup = await self._make_backup(tmp_path)
        target = tmp_path / "restc" / "asuna.db"
        restore_moment = NOW + timedelta(days=3)
        started, release = asyncio.Event(), asyncio.Event()

        async def blocking(cutoff_repo, owner_id, at):  # noqa: ANN001
            started.set()
            await release.wait()  # invalidación "bloqueada"
            await cutoff_repo.advance(owner_id, at)  # persiste de verdad

        monkeypatch.setattr(
            restore_mod, "invalidate_context_after_restore", blocking
        )
        task = asyncio.ensure_future(
            restore_asuna(backup, target, "max", now=restore_moment)
        )
        await asyncio.wait_for(started.wait(), timeout=5)
        assert target.is_file()  # el respaldo YA está instalado
        # Cancelación exterior mientras la invalidación está bloqueada.
        task.cancel()
        await asyncio.sleep(0.05)
        assert not task.done()  # la invalidación protegida NO se interrumpió
        release.set()  # liberar la invalidación
        with pytest.raises(asyncio.CancelledError):
            await task  # la cancelación se propaga AL FINAL
        # El cutoff quedó persistido y la Database quedó cerrada.
        assert not is_database_open(target)
        db = Database(target)
        try:
            assert await ContextCutoffRepo(db).get("max") == restore_moment
        finally:
            await db.close()

    async def test_repeated_cancel_leaves_no_orphan_task(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from asuna.storage.db import is_database_open
        import asuna.core.memory.restore as restore_mod

        backup = await self._make_backup(tmp_path)
        target = tmp_path / "restr" / "asuna.db"
        restore_moment = NOW + timedelta(days=4)
        started, release = asyncio.Event(), asyncio.Event()

        async def blocking(cutoff_repo, owner_id, at):  # noqa: ANN001
            started.set()
            await release.wait()
            await cutoff_repo.advance(owner_id, at)

        monkeypatch.setattr(
            restore_mod, "invalidate_context_after_restore", blocking
        )
        task = asyncio.ensure_future(
            restore_asuna(backup, target, "max", now=restore_moment)
        )
        await asyncio.wait_for(started.wait(), timeout=5)
        # Cancelaciones REPETIDAS durante la ventana bloqueada.
        task.cancel()
        await asyncio.sleep(0.01)
        task.cancel()
        await asyncio.sleep(0.01)
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        # La invalidación completó (no quedó huérfana) y la base quedó cerrada.
        assert not is_database_open(target)
        db = Database(target)
        try:
            assert await ContextCutoffRepo(db).get("max") == restore_moment
        finally:
            await db.close()
